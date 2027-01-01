"""A search request from scope to results (docs/spec.md 11.3, 13).

Stages: scope (13.2), the query plan with expansion by the `prompt` backend (13.3), the
lexical and vector legs (13.4, 13.5), fusion with leg weights, the protected original and
the cut (13.6), rerank by the `llm` backend (13.8), and results (13.9). Hit expansion,
the `qmd` expansion backend and the `cross-encoder` rerank report `unavailable`.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from opentelemetry import trace
from psycopg import AsyncConnection
from psycopg.errors import QueryCanceled
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from pg_retrieve import access
from pg_retrieve.access import StoredText
from pg_retrieve.auth.model import Caller
from pg_retrieve.chat import Chat
from pg_retrieve.config import Config, Prompt
from pg_retrieve.embedding import Embedder
from pg_retrieve.embedding.errors import EmbeddingError
from pg_retrieve.indexes import stats
from pg_retrieve.indexes.store import Index, lexical_backend, normaliser_for, outdated
from pg_retrieve.normalising import Normaliser
from pg_retrieve.plain import Body
from pg_retrieve.search import fusion, legs, lexquery
from pg_retrieve.search import scope as scope_mod
from pg_retrieve.search.expansion import Expander, Expansion, ExpansionError
from pg_retrieve.search.fusion import Fused, RankedList
from pg_retrieve.search.rerank import Candidate, Reranker, blend
from pg_retrieve.search.scope import ScopeError, Target

QueryText = Annotated[str, Field(min_length=1, max_length=1000)]
Status = Literal["off", "ok", "partial", "failed", "unavailable"]


class SearchError(ScopeError):
    """A request the pipeline cannot answer; carries the HTTP status."""


class LegWeightsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lex: float | None = Field(None, gt=0, le=10)
    vec: float | None = Field(None, gt=0, le=10)


class SearchRequest(Body):
    """The body of `POST /search` and the MCP `search` tool (4.4, 11.3, 13.1)."""

    query: QueryText | None = None
    lex: list[QueryText] = Field(default_factory=list, max_length=4)
    vec: list[QueryText] = Field(default_factory=list, max_length=4)
    hyde: str | None = Field(None, min_length=1, max_length=4000)
    collections: list[str] | None = None
    filters: dict[str, Any] | None = None
    mode: Literal["lex", "vec", "hybrid"] = "hybrid"
    expand: bool | None = None
    rerank: bool | None = None
    expand_hits: bool = False
    lex_ranker: Literal["ts_rank_cd", "bm25"] | None = None
    leg_weights: LegWeightsRequest | None = None
    protect: int | None = Field(None, ge=0)
    explain: bool = False
    limit: int = Field(10, ge=1)
    max_per_doc: int | None = Field(None, ge=1)
    fields: list[str] = Field(default_factory=list)
    text: Literal["snippet", "full"] = "snippet"

    @model_validator(mode="after")
    def _some_query(self) -> SearchRequest:
        if not (self.query or self.lex or self.vec):
            raise ValueError("at least one of query, lex, vec is required")
        return self


@dataclass(frozen=True)
class Context:
    """What the pipeline needs from the service, built once per process."""

    config: Config
    pool: AsyncConnectionPool
    embedders: Mapping[str, Embedder]
    vectors: legs.QueryVectors
    tracer: trace.Tracer
    chats: Mapping[str, Chat] = field(default_factory=dict)
    expander: Expander = field(default_factory=lambda: Expander(0))
    reranker: Reranker = field(default_factory=lambda: Reranker(0))


# query plan (13.3) --------------------------------------------------------------------------


@dataclass(frozen=True)
class Planned:
    text: str
    weight: float
    source: Literal["original", "lex", "vec", "hyde"]
    expanded: bool = False

    def out(self) -> dict[str, Any]:
        return {
            "text": self.text, "weight": self.weight, "source": self.source,
            "expanded": self.expanded,
        }  # fmt: skip


def plan(
    req: SearchRequest, config: Config, expansion: Expansion | None = None
) -> tuple[list[Planned], list[Planned]]:
    """The lexical and the vector queries, with their fusion weights."""
    lex: list[Planned] = []
    vec: list[Planned] = []
    if req.query:
        w = config.search.original_weight
        lex.append(Planned(req.query, w, "original"))
        vec.append(Planned(req.query, w, "original"))
    lex += [Planned(t, 1.0, "lex") for t in req.lex]
    vec += [Planned(t, 1.0, "vec") for t in req.vec]
    if req.hyde:
        vec.append(Planned(req.hyde, 1.0, "hyde"))
    if expansion is not None:
        lex += [Planned(t, 1.0, "lex", True) for t in expansion.lex]
        vec += [Planned(t, 1.0, "vec", True) for t in expansion.vec]
        if expansion.hyde:
            vec.append(Planned(expansion.hyde, 1.0, "hyde", True))
    if req.mode == "lex":
        vec = []
    elif req.mode == "vec":
        lex = []
    if not lex and not vec:
        raise SearchError(422, "nothing_to_search", f"no query goes to the legs of mode {req.mode}")
    return _dedupe(lex), _dedupe(vec)


def _dedupe(queries: list[Planned]) -> list[Planned]:
    """One query per text (a hyde passage apart), with the larger weight."""
    best: dict[tuple[str, bool], Planned] = {}
    for q in queries:
        key = (q.text, q.source == "hyde")
        if key not in best or q.weight > best[key].weight:
            best[key] = q
    return list(best.values())


# the search ---------------------------------------------------------------------------------


_Job = Callable[[AsyncConnection[Any]], Awaitable[legs.LegResult]]


@dataclass
class _VecState:
    vectors: dict[Planned, list[float]]
    unavailable: dict[str, str]  # collection -> reason


async def search(ctx: Context, who: Caller, req: SearchRequest) -> dict[str, Any]:
    """Takes its connections from the pool, one step at a time: the caller of this must
    not hold one (1.5, 13.10)."""
    cfg = ctx.config.search
    if req.limit > cfg.limit_max:
        raise SearchError(422, "invalid", f"limit is at most {cfg.limit_max}")
    with ctx.tracer.start_as_current_span("search") as span:
        try:
            async with asyncio.timeout(cfg.timeout_ms / 1000):
                out = await _search(ctx, who, req)
        except TimeoutError as exc:
            raise SearchError(503, "search_timeout", "the search took too long") from exc
        _search_attributes(span, ctx.config, req, out)
        ctx_span = span.get_span_context()
        out["trace_id"] = format(ctx_span.trace_id, "032x") if ctx_span.is_valid else None
    return out


async def _search(ctx: Context, who: Caller, req: SearchRequest) -> dict[str, Any]:
    config = ctx.config
    cfg = config.search
    restricted = config.access.restricted_text
    timings: dict[str, float] = {}
    clock = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        timings[name] = round((now - clock) * 1000, 1)
        clock = now

    async with ctx.pool.connection() as conn:
        sc = await scope_mod.resolve(conn, who, req.collections, req.filters)
        _check_fields(req.fields, sc.targets)
        norms: dict[_Norm, Normaliser] = {}
        if req.mode != "vec" and (req.query or req.lex):  # else no lexical query runs
            for t in sc.targets:
                if _norm(t.index) not in norms:
                    norms[_norm(t.index)] = await normaliser_for(conn, t.index)
    lap("scope")
    with ctx.tracer.start_as_current_span("search.expand") as span:
        exp_status, exp_prompt, expansion = await _expand(ctx, req, sc.targets)
        _stage_status(span, exp_status)
        if expansion is not None:
            span.set_attribute("pg_retrieve.expand.lex", len(expansion.lex))
            span.set_attribute("pg_retrieve.expand.vec", len(expansion.vec))
            span.set_attribute("pg_retrieve.expand.hyde", expansion.hyde is not None)
    lap("expand")
    lex_q, vec_q = plan(req, config, expansion)
    ranker = req.lex_ranker or config.lexical.ranker

    vs = await _embed(ctx, sc.targets, vec_q)
    lap("embed")

    lex = await _lexical(ctx, sc.targets, norms, lex_q, ranker)
    notes = list(lex.notes)
    jobs: list[tuple[fusion.Leg, Planned, Target, _Job]] = []
    for q in lex_q:
        for t in lex.targets:
            key = (_norm(t.index), q.text)
            job = _lex_job(config, t.index, lex.queries[key], sc.filter, lex.terms.get(key))
            jobs.append(("lex", q, t, job))
    for q in vec_q:
        for t in sc.targets:
            if t.collection not in vs.unavailable:
                jobs.append(("vec", q, t, _vec_job(config, t.index, vs.vectors[q], sc.filter)))
    results = await _run(ctx, jobs)
    lap("legs")

    # one list per query and leg, over all collections (13.6)
    answers: dict[tuple[fusion.Leg, Planned], list[tuple[str, list[legs.Hit]]]] = {}
    cut_short: list[dict[str, str]] = []
    for (leg, q, t, _), res in zip(jobs, results, strict=True):
        answers.setdefault((leg, q), []).append((t.collection, res.hits))
        if res.cut_short:
            cut_short.append({"collection": t.collection, "query": q.text})
        notes += [n for n in res.notes if n not in notes]
    lists: list[RankedList] = []
    originals: list[RankedList] = []
    for (leg, q), got in answers.items():
        size = cfg.lex_k if leg == "lex" else cfg.vec_k
        lists.append(RankedList(leg, q.text, q.weight, fusion.merge(got, size)))
        if q.source == "original":
            originals.append(lists[-1])
    if not lists and vs.unavailable:
        raise SearchError(503, "model_unavailable", "no list could run", problems=vs.unavailable)
    max_per_doc = req.max_per_doc or cfg.max_per_doc
    given = req.leg_weights or LegWeightsRequest()
    weights: dict[fusion.Leg, float] = {
        "lex": given.lex or cfg.rrf.leg_weights.lex,
        "vec": given.vec or cfg.rrf.leg_weights.vec,
    }
    n = max(cfg.fuse_k, req.limit)
    protect = req.protect if req.protect is not None else cfg.rrf.protect_k
    if req.protect is not None and req.protect > cfg.limit_max:
        raise SearchError(422, "invalid", f"protect is at most {cfg.limit_max}")
    protect = min(protect, n) if expansion is not None else 0
    with ctx.tracer.start_as_current_span("search.fuse") as span:
        fused = fusion.fuse(lists, cfg.rrf.k, cfg.rrf.top_bonus, weights)
        first: list[Fused] = []
        if protect:
            by_id = {f.row_id: f for f in fused}
            own = fusion.fuse(originals, cfg.rrf.k, cfg.rrf.top_bonus, weights)
            first = [by_id[f.row_id] for f in fusion.cut(own, max_per_doc, protect)]
            for f in first:
                f.protected = True
        candidates = fusion.cut(fused, max_per_doc, n, first)
        span.set_attribute("pg_retrieve.lists", len(lists))
        span.set_attribute("pg_retrieve.candidates.in", len(fused))
        span.set_attribute("pg_retrieve.candidates.out", len(candidates))
        span.set_attribute("pg_retrieve.protected", len(first))
        _stage_status(span, "ok")
    lap("fuse")

    if req.expand_hits:  # no package provides the hook yet (13.7)
        with ctx.tracer.start_as_current_span("search.expand_hits") as span:
            _stage_status(span, "unavailable")
    async with ctx.pool.connection() as conn:
        rows = await _rows(conn, candidates)
    # chunks replaced or rebuilt since the legs ran are gone; the others move up (13.9)
    candidates = [f for f in candidates if f.row_id in rows]
    with ctx.tracer.start_as_current_span("search.rerank") as span:
        rerank_status, rerank_scores, finals = await _rerank(ctx, req, candidates, rows)
        _stage_status(span, rerank_status)
        span.set_attribute("pg_retrieve.candidates.in", len(candidates))
        span.set_attribute("pg_retrieve.scored", sum(x is not None for x in rerank_scores))
    order = sorted(range(len(candidates)), key=lambda i: (-finals[i], i))
    if rerank_status != "ok":
        order = list(range(len(candidates)))  # a partial rerank never reorders (13.8)
    final = [candidates[i] for i in order[: req.limit]]
    scored = {candidates[i].row_id: (rerank_scores[i], finals[i]) for i in order}
    lap("rerank")
    roles = {t.collection: t.role for t in sc.targets}

    def released(collection: str, fields: Mapping[str, Any] | None) -> access.Release:
        return access.release(restricted, who, roles[collection], fields)

    hits = _hits(rows, final, scored, req, lex.ranker, lex_q, cfg.snippet_chars, released)
    lap("results")
    timings["total"] = round(sum(timings.values()), 1)

    lex_status: Status = "off"
    if lex_q and sc.targets:
        ran = len(lex.targets)
        lex_status = "ok" if ran == len(sc.targets) else ("partial" if ran else "failed")
    vec_status: Status = "off"
    if vec_q and sc.targets:
        ran = len(sc.targets) - len(vs.unavailable)
        vec_status = "ok" if not vs.unavailable else ("partial" if ran else "failed")
    return {
        "hits": hits,
        "indexes": {t.collection: t.index.versions() for t in sc.targets},
        "queries": {"lex": [q.out() for q in lex_q], "vec": [q.out() for q in vec_q]},
        "legs": {"lex": lex_status, "vec": vec_status},
        "vector_unavailable": vs.unavailable,
        "cut_short": cut_short,
        "lex_ranker": ranker if lex_q else None,
        "lex_stats_at": lex.stats_at,
        "leg_weights": weights,
        "protect": protect,
        "expansion_prompt": exp_prompt,
        "stages": {
            "expansion": exp_status,
            "hit_expansion": "unavailable" if req.expand_hits else "off",
            "rerank": rerank_status,
        },
        "notes": notes,
        "timings_ms": timings,
    }


def _stage_status(span: trace.Span, status: Status) -> None:
    """`ok`, `partial`, `failed`, or `skipped` with the reason (15.3)."""
    if status in ("off", "unavailable"):
        span.set_attribute("pg_retrieve.stage.status", "skipped")
        span.set_attribute("pg_retrieve.stage.reason", status)
    else:
        span.set_attribute("pg_retrieve.stage.status", status)


def _search_attributes(
    span: trace.Span, config: Config, req: SearchRequest, out: dict[str, Any]
) -> None:
    """Ids, sizes and switches of a search (15.3); its texts only with capture (15.5)."""
    indexes = out["indexes"]
    lex, vec = out["queries"]["lex"], out["queries"]["vec"]
    attrs: dict[str, Any] = {
        "pg_retrieve.collections": list(indexes),
        "pg_retrieve.fingerprints": [v["fingerprint"] or "" for v in indexes.values()],
        "pg_retrieve.config_hash": config.config_hash,
        "pg_retrieve.search.mode": req.mode,
        "pg_retrieve.search.limit": req.limit,
        "pg_retrieve.search.expansion": out["stages"]["expansion"],
        "pg_retrieve.search.rerank": out["stages"]["rerank"],
        "pg_retrieve.search.expand_hits": req.expand_hits,
        "pg_retrieve.search.lex_ranker": out["lex_ranker"] or "",
        "pg_retrieve.search.lex_queries": len(lex),
        "pg_retrieve.search.vec_queries": len(vec),
        "pg_retrieve.search.lex_query_lengths": [len(q["text"]) for q in lex],
        "pg_retrieve.search.vec_query_lengths": [len(q["text"]) for q in vec],
        "pg_retrieve.search.hit_count": len(out["hits"]),
        "pg_retrieve.search.hits": [h["chunk_id"] for h in out["hits"]],
    }
    if config.telemetry.capture_content:
        attrs["pg_retrieve.search.query"] = req.query or ""
        attrs["pg_retrieve.search.lex_texts"] = [q["text"] for q in lex]
        attrs["pg_retrieve.search.vec_texts"] = [q["text"] for q in vec]
    span.set_attributes(attrs)


async def _expand(
    ctx: Context, req: SearchRequest, targets: list[Target]
) -> tuple[Status, dict[str, Any] | None, Expansion | None]:
    """Status, prompt used and expansion of the human query (13.3)."""
    cfg = ctx.config.search.expand
    on = req.expand if req.expand is not None else cfg.enabled
    if not on or not req.query or req.lex or req.vec:
        return "off", None, None
    model = ctx.chats.get(cfg.model) if cfg.model else None
    name = _expand_prompt(ctx.config.prompts, targets, cfg.prompt)
    if cfg.backend != "prompt" or model is None or name is None:
        return "unavailable", None, None
    prompt = ctx.config.prompts[name]
    used = {"name": name, "version": prompt.version}
    try:
        return "ok", used, await ctx.expander.expand(model, name, prompt, req.query, cfg)
    except ExpansionError:
        return "failed", used, None


def _expand_prompt(
    prompts: Mapping[str, Prompt], targets: list[Target], default: str
) -> str | None:
    """The prompt all collections name in their profile, else the default (7.5)."""
    named = {(t.profile.get("search") or {}).get("expand_prompt") for t in targets}
    if len(named) == 1:
        (one,) = named
        if isinstance(one, str) and one in prompts:
            return one
    return default if default in prompts else None


async def _rerank(
    ctx: Context, req: SearchRequest, candidates: list[Fused], rows: dict[int, Any]
) -> tuple[Status, list[float | None], list[float]]:
    """Status, rerank score and final score per candidate, in candidate order (13.8)."""
    cfg = ctx.config.search.rerank
    rrf = [f.rrf for f in candidates]
    none: list[float | None] = [None] * len(candidates)
    on = req.rerank if req.rerank is not None else cfg.enabled
    if not on or not candidates:
        return "off", none, rrf
    model = ctx.chats.get(cfg.model) if cfg.model else None
    if cfg.backend != "llm" or model is None or cfg.prompt not in ctx.config.prompts:
        return "unavailable", none, rrf
    query = req.query or (req.vec[0] if req.vec else req.lex[0])
    items = []
    for f in candidates:
        r = rows[f.row_id]
        heading = list(r[3])
        context = str(r[11]) if not heading else f"{r[11]} | {' > '.join(heading)}"
        items.append(Candidate(f.chunk_id, context, r[9].internal()))
    prompt = ctx.config.prompts[cfg.prompt]
    got = await ctx.reranker.score(model, cfg.prompt, prompt, query, items, cfg)
    if got.status != "ok":
        return got.status, got.scores, rrf
    scores = [s for s in got.scores if s is not None]
    return "ok", got.scores, blend(rrf, scores, cfg)


def _check_fields(names: list[str], targets: list[Target]) -> None:
    declared = {f for t in targets for f in t.profile.get("fields", {})} | {"source"}
    unknown = [n for n in names if n not in declared]
    if unknown:
        raise SearchError(
            422, "invalid_field", f"not declared in the collections searched: {', '.join(unknown)}"
        )


async def _embed(ctx: Context, targets: list[Target], queries: list[Planned]) -> _VecState:
    """The query vectors of the service's model, and the collections they do not fit."""
    state = _VecState({}, {})
    if not queries:
        return state
    embedder = ctx.embedders.get(ctx.config.index.embedding or "")
    for t in targets:
        reason = _no_vectors(ctx, t.index, embedder)
        if reason is not None:
            state.unavailable[t.collection] = reason
    if embedder is None or len(state.unavailable) == len(targets):
        return state
    cfg = ctx.config.search.embed
    second = None if cfg.second_try_ms is None else cfg.second_try_ms / 1000
    try:
        async with asyncio.timeout(cfg.timeout_ms / 1000):
            got = await asyncio.gather(
                *(
                    ctx.vectors.get(
                        embedder, q.text, passage=q.source == "hyde", second_try_s=second
                    )
                    for q in queries
                )
            )
    except (TimeoutError, EmbeddingError) as exc:
        failed = "timed out" if isinstance(exc, TimeoutError) else str(exc)
        for t in targets:
            state.unavailable.setdefault(t.collection, f"embedding failed: {failed}")
        return state
    state.vectors = dict(zip(queries, got, strict=True))
    return state


def _no_vectors(ctx: Context, index: Index, embedder: Embedder | None) -> str | None:
    """Why the vector leg leaves the index out, or None (3.3)."""
    if index.embed_model is None:
        return "the index has no embedding"
    name = ctx.config.index.embedding
    if name is None:
        return "the service has no embedding model"
    if "embedding" in outdated(index, ctx.config):
        return "the index is outdated: its vectors are of another model; rebuild it"
    if embedder is None or not embedder.available:
        return f"model {name} is not available"
    if embedder.fingerprint != index.fingerprint:
        return f"model {name} does not have the index's fingerprint"
    return None


_Norm = tuple[str, int | None]


def _norm(index: Index) -> _Norm:
    """What decides an index's lexical queries: the same for all that are up to date."""
    return index.normaliser, index.lexicon_id


@dataclass
class _Lexical:
    """What the lexical leg of a request runs with, the same for all collections (6.4)."""

    ranker: str
    targets: list[Target]
    queries: dict[tuple[_Norm, str], lexquery.LexQuery] = field(default_factory=dict)
    terms: dict[tuple[_Norm, str], stats.Terms] = field(default_factory=dict)  # bm25 only
    stats_at: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


async def _lexical(
    ctx: Context,
    targets: list[Target],
    norms: Mapping[_Norm, Normaliser],
    queries: list[Planned],
    ranker: str,
) -> _Lexical:
    config = ctx.config
    backend = lexical_backend(config)
    out = _Lexical(ranker, [t for t in targets if t.index.lexical_backend == backend])
    if not queries or not targets:
        return out
    left = [t.collection for t in targets if t.index.lexical_backend != backend]
    if left:
        out.notes.append(f"outdated index, no lexical hits until it is rebuilt: {', '.join(left)}")
    others = [
        t.collection
        for t in out.targets
        if not {"normaliser", "lexicon"}.isdisjoint(outdated(t.index, config))
    ]
    if others and len(targets) > 1:
        out.notes.append(
            "outdated index, its lexical scores are only roughly comparable with the others:"
            f" {', '.join(others)}"
        )
    for t in out.targets:
        for q in queries:
            key = (_norm(t.index), q.text)
            if key not in out.queries:
                out.queries[key] = lexquery.build(norms[key[0]], q.text)
    if ranker != "bm25" or not out.targets:
        return out
    async with ctx.pool.connection() as conn:
        known = await stats.of_indexes(conn, [t.index.id for t in out.targets])
        if not known:  # not yet (6.5): ts_rank_cd stands in, and says so
            out.ranker = "ts_rank_cd"
            out.notes.append("bm25 statistics are not available yet; ranked with ts_rank_cd")
            return out
        for key, lq in out.queries.items():
            out.terms[key] = await stats.terms(conn, known, lq.lexemes)
    without = []
    for t in out.targets:
        if t.index.id in known:
            out.stats_at[t.collection] = known[t.index.id].refreshed_at.isoformat()
        else:
            without.append(t.collection)
    if without:
        out.notes.append(
            f"no bm25 statistics yet, scored with those of the others: {', '.join(without)}"
        )
    return out


def _lex_job(
    config: Config, index: Index, q: lexquery.LexQuery, predicate: Any, bm25: stats.Terms | None
) -> _Job:
    k = config.search.lex_k

    async def run(c: AsyncConnection[Any]) -> legs.LegResult:
        return await legs.lexical(c, config, index, q, predicate, k, bm25)

    return run


def _vec_job(config: Config, index: Index, qv: list[float], predicate: Any) -> _Job:
    k = config.search.vec_k

    async def run(c: AsyncConnection[Any]) -> legs.LegResult:
        return await legs.vector(c, config, index, qv, predicate, k)

    return run


async def _run(
    ctx: Context, jobs: list[tuple[fusion.Leg, Planned, Target, _Job]]
) -> list[legs.LegResult]:
    """Every list on its own pooled connection, `search.leg_concurrency` at a time (13.10)."""
    gate = asyncio.Semaphore(ctx.config.search.leg_concurrency)

    async def one(leg: fusion.Leg, q: Planned, t: Target, fn: _Job) -> legs.LegResult | None:
        with ctx.tracer.start_as_current_span(f"search.{leg}") as span:
            span.set_attributes(
                {
                    "pg_retrieve.collection": t.collection,
                    "pg_retrieve.query.source": q.source,
                    "pg_retrieve.query.expanded": q.expanded,
                    "pg_retrieve.query.length": len(q.text),
                    "pg_retrieve.query.weight": q.weight,
                }
            )
            async with gate, ctx.pool.connection() as c:
                try:
                    res = await fn(c)
                except QueryCanceled:
                    _stage_status(span, "failed")
                    span.set_attribute("error.type", "statement_timeout")
                    return None
            span.set_attribute("pg_retrieve.candidates.out", len(res.hits))
            if leg == "vec":
                span.set_attribute("pg_retrieve.vec.exact", res.exact)
                span.set_attribute("pg_retrieve.vec.cut_short", res.cut_short)
            _stage_status(span, "ok")
            return res

    results = await asyncio.gather(*(one(*job) for job in jobs))
    done = [r for r in results if r is not None]
    if len(done) < len(results):
        raise SearchError(503, "search_timeout", "a search leg exceeded the database timeout")
    return done


# results (13.9) -----------------------------------------------------------------------------

_HIT = (
    "SELECT c.id, c.chunk_id, c.part, c.heading_path, c.line_start, c.line_end,"
    " c.page_start, c.page_end, c.doc_version,"
    " CASE WHEN c.doc_version = d.version"
    " THEN substr(d.text, c.char_start + 1, c.char_end - c.char_start) ELSE c.text END,"
    " d.doc_id, d.title, d.origin, d.fields, d.source"
    " FROM chunks c JOIN documents d ON d.id = c.document_id"
    " WHERE c.id = ANY(%s)"
)


async def _rows(conn: AsyncConnection[Any], candidates: list[Fused]) -> dict[int, Any]:
    cur = await conn.execute(_HIT, ([f.row_id for f in candidates],))
    return {int(r[0]): (*r[:9], StoredText(str(r[9])), *r[10:]) for r in await cur.fetchall()}


def _hits(
    rows: dict[int, Any],
    final: list[Fused],
    scored: dict[int, tuple[float | None, float]],
    req: SearchRequest,
    ranker: str,
    lex_q: list[Planned],
    width: int,
    released: Callable[[str, Mapping[str, Any] | None], access.Release],
) -> list[dict[str, Any]]:
    phrases, terms = _snippet_terms([q.text for q in lex_q] + ([req.query] if req.query else []))
    out: list[dict[str, Any]] = []
    for f in final:
        r = rows[f.row_id]
        rel = released(f.collection, r[13])
        hit: dict[str, Any] = {
            "chunk_id": f.chunk_id,
            "collection": f.collection,
            "doc_id": r[10],
            "title": r[11],
            "version": r[8],
            "part": r[2],
            "heading_path": list(r[3]),
            "lines": [r[4], r[5]],
            "pages": None if r[6] is None else [r[6], r[7]],
            "origin": r[12],
        }
        if req.text == "full" and not rel.limited:
            hit["text"] = rel.full(r[9])
        else:
            hit["snippet"] = rel.snippet(r[9], int(r[4]), width, phrases, terms)
        hit.update(rel.marks)
        hit["scores"] = {
            "lex": f.lex,
            "lex_ranker": ranker if f.lex is not None else None,
            "vector": f.vector,
            "rrf": f.rrf,
            "rerank": scored[f.row_id][0],
            "final": scored[f.row_id][1],
        }
        if f.protected:
            hit["scores"]["protected"] = True
        if req.explain:
            hit["ranks"] = [
                {"leg": x.leg, "query": x.query, "rank": x.rank, "score": x.score} for x in f.ranks
            ]
        if req.fields:
            fields: dict[str, Any] = r[13] or {}
            hit["fields"] = {n: r[14] if n == "source" else fields.get(n) for n in req.fields}
        out.append(hit)
    return out


def _snippet_terms(queries: list[str]) -> tuple[list[str], list[str]]:
    phrases: list[str] = []
    terms: list[str] = []
    for text in queries:
        p = lexquery.parse(text)
        phrases += [
            x.strip() for x in p.phrases if len(x.strip()) >= 3 and x.strip() not in phrases
        ]
        terms += [t for t in p.terms if len(t) >= 3 and t not in terms]
    return phrases, terms
