"""The search legs against a small collection (docs/spec.md 13.2 to 13.5)."""

from __future__ import annotations

import asyncio
import math
import re
import zlib
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, token_for
from psycopg import AsyncConnection

from pg_retrieve.auth import store as auth_store
from pg_retrieve.config import EmbeddingModel, QueryEmbedConfig
from pg_retrieve.indexes import queue
from pg_retrieve.normalising import Normaliser
from pg_retrieve.search import legs, lexquery
from pg_retrieve.search import scope as scope_mod
from pg_retrieve.search.scope import ScopeError

pytestmark = pytest.mark.db

COLL = "delphi/notes"
DIM = 32
MODEL: dict[str, Any] = {
    "backend": "openai",
    "endpoint": "gw",
    "model": "bow",
    "repository": "test/bow",
    "revision": "1",
    "dimension": DIM,
    "max_input_tokens": 8192,
    "document_prefix": "passage: ",
    "query_prefix": "query: ",
}

DOCS: dict[str, tuple[str, dict[str, Any]]] = {
    "b-life": (
        "# B lifetime\n\nThe b quark lifetime measured with $\\alpha_s$ corrections.\n",
        {"year": 1995, "kind": "note", "card": {"topics": ["b physics", "lifetimes"]},
         "doi": "10.1000/ABC"},
    ),
    "charm": (
        "# Charm\n\nThe charm quark lifetime measured at the Z0 peak.\n",
        {"year": 1997, "kind": "paper", "card": {"topics": ["charm", "lifetimes"]}},
    ),
    "alphas": (
        "# Strong coupling\n\nαs from event shapes at √s = 91 GeV.\n",
        {"year": 1999, "kind": "thesis", "card": {"topics": ["qcd"]},
         "title": "Strong coupling from event shapes",
         "authors": ["A. One", "B. Two", "C. Three"]},
    ),
}  # fmt: skip


class BagOfWords:
    """Deterministic vectors: hashed word counts, so shared words mean similar vectors."""

    def __init__(self) -> None:
        self.fingerprint = EmbeddingModel.model_validate(MODEL).fingerprint
        self.dimension = DIM
        self.batch_size = 8
        self.document_prefix = MODEL["document_prefix"]
        self.query_prefix = MODEL["query_prefix"]
        self.available = True

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * DIM
            for w in re.findall(r"[a-z]{3,}", t.lower()):
                if w not in ("passage", "query", "the"):
                    v[zlib.crc32(w.encode()) % DIM] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


@pytest.fixture
def embedders() -> dict[str, Any]:
    return {"bow": BagOfWords()}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {
        "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": {"bow": MODEL}},
        "index": {
            "defaults": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@latest"}
        },
    }


@pytest.fixture
def corpus(client: TestClient, root: str) -> str:
    r = client.post(
        "/collections", json={"name": COLL, "profile": "scientific@latest"}, headers=h(root)
    )
    assert r.status_code == 201, r.text
    for doc_id, (text, meta) in DOCS.items():
        put(client, root, doc_id, text, meta)
    drain(client)
    return root


def put(client: TestClient, token: str, doc_id: str, text: str, meta: dict[str, Any]) -> None:
    r = client.put(
        f"/collections/{COLL}/documents/{doc_id}",
        json={"text": text, "metadata": meta},
        headers=h(token),
    )
    assert r.status_code == 200, r.text


def drain(client: TestClient) -> None:
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    while client.portal.call(queue.work_once, svc.pool, svc.config, svc.embedders):
        pass


Body = Callable[[AsyncConnection[Any], scope_mod.Scope], Awaitable[Any]]


def in_scope(
    client: TestClient,
    token: str,
    body: Body,
    *,
    collections: list[str] | None = None,
    filters: dict[str, Any] | None = None,
) -> Any:
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def run() -> Any:
        async with svc.pool.connection() as conn:
            who = await auth_store.authenticate(conn, token, svc.config.auth, svc.static_groups)
            assert who is not None
            sc = await scope_mod.resolve(conn, who, collections, filters)
            return await body(conn, sc)

    assert client.portal is not None
    return client.portal.call(run)


def lex(client: TestClient, token: str, text: str, **kw: Any) -> list[str]:
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def body(conn: AsyncConnection[Any], sc: scope_mod.Scope) -> list[str]:
        t = sc.targets[0]
        from pg_retrieve.indexes.store import normaliser_for

        norm: Normaliser = await normaliser_for(conn, t.index)
        res = await legs.lexical(
            conn, svc.config, t.index, lexquery.build(norm, text), sc.filter, 10
        )
        return await doc_ids(conn, [x.document_id for x in res.hits])

    return list(in_scope(client, token, body, **kw))


def vec(client: TestClient, token: str, text: str, **kw: Any) -> tuple[list[str], bool]:
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def body(conn: AsyncConnection[Any], sc: scope_mod.Scope) -> tuple[list[str], bool]:
        t = sc.targets[0]
        qv = await legs.QueryVectors(10).get(svc.embedders["bow"], text)
        res = await legs.vector(conn, svc.config, t.index, qv, sc.filter, 10)
        return await doc_ids(conn, [x.document_id for x in res.hits]), res.exact

    out: tuple[list[str], bool] = in_scope(client, token, body, **kw)
    return out


async def doc_ids(conn: AsyncConnection[Any], ids: list[int]) -> list[str]:
    cur = await conn.execute(
        "SELECT d.doc_id FROM unnest(%s::bigint[]) WITH ORDINALITY AS x(id, n)"
        " JOIN documents d ON d.id = x.id ORDER BY x.n",
        (ids,),
    )
    return [str(r[0]) for r in await cur.fetchall()]


# lexical leg --------------------------------------------------------------------------------


def test_lexical_terms_phrases_and_exclusions(client: TestClient, corpus: str) -> None:
    assert lex(client, corpus, "charm") == ["charm"]
    assert sorted(lex(client, corpus, "lifetimes")) == ["b-life", "charm"]  # stemmed
    assert lex(client, corpus, "lifetime -charm") == ["b-life"]
    assert lex(client, corpus, '"charm quark"') == ["charm"]
    assert lex(client, corpus, '"quark charm"') == []  # order matters in a phrase
    assert lex(client, corpus, 'lifetime -"charm quark"') == ["b-life"]
    assert lex(client, corpus, "the of") == []  # stopwords only: no query, no error


@pytest.mark.parametrize("ranker", ["ts_rank_cd", "bm25"])
def test_a_phrase_among_stopwords_is_scored_by_its_words(
    client: TestClient, corpus: str, ranker: str
) -> None:
    client.post(f"/collections/{COLL}/index:refresh-stats", headers=h(corpus))

    def hits(query: str) -> list[tuple[str, float]]:
        r = search(client, corpus, query=query, mode="lex", lex_ranker=ranker)
        assert r.status_code == 200, r.text
        return [(x["doc_id"], x["scores"]["lex"]) for x in r.json()["hits"]]

    alone = hits('"charm quark"')
    assert [d for d, _ in alone] == ["charm"]
    assert hits('what is the "charm quark"') == alone
    assert hits('what is the "charm quark" -lifetime') == []
    # with a real term the phrase only restricts
    assert hits('the peak "charm quark"') == hits('peak "charm quark"') != alone
    assert hits('bottomonium "charm quark"') == []


def test_lexical_symbols_meet_their_spellings(client: TestClient, corpus: str) -> None:
    for spelling in ("alpha_s", "αs", "$\\alpha_{S}$"):
        assert sorted(lex(client, corpus, spelling)) == ["alphas", "b-life"], spelling
    assert lex(client, corpus, "sqrt(s)") == ["alphas"]
    assert lex(client, corpus, "Z°") == ["charm"]
    assert lex(client, corpus, "alpha") == []  # the symbol is not its base word


def test_filters(client: TestClient, corpus: str) -> None:
    def f(**filters: Any) -> list[str]:
        return sorted(lex(client, corpus, "lifetime OR coupling OR αs", filters=filters))

    assert f(year={"from": 1996}) == ["alphas", "charm"]
    assert f(year=[1995, 1999]) == ["alphas", "b-life"]
    assert f(kind="note") == ["b-life"]
    assert f(topics="lifetimes") == ["b-life", "charm"]
    assert f(topics={"all": ["charm", "lifetimes"]}) == ["charm"]
    assert f(authors={"max_len": 2}) == ["b-life", "charm"]  # no authors counts as 0
    assert f(title="coupl") == ["alphas"]
    assert f(alias="doi:10.1000/abc") == ["b-life"]  # normalised as at write time
    assert f(authors="One") == ["alphas"]  # stored as "A. One", "B. Two", "C. Three"
    assert f(authors="One A") == ["alphas"]
    assert f(authors="One B") == []
    assert f(authors="Two, B.") == ["alphas"]
    assert f(authors=["Four", "three"]) == ["alphas"]
    assert f(authors={"all": ["One", "Two"]}) == ["alphas"]
    assert f(authors={"all": ["One", "Four"]}) == []
    assert f(authors={"any": ["One"], "max_len": 2}) == []
    bad_filters: list[dict[str, Any]] = [
        {"nope": 1}, {"authors": "K."}, {"authors": 5}, {"authors": []},
        {"year": "x"}, {"kind": {"from": 1}},
    ]  # fmt: skip
    for bad in bad_filters:
        with pytest.raises(ScopeError) as info:
            lex(client, corpus, "lifetime", filters=bad)
        assert info.value.status == 422, bad


@pytest.mark.parametrize("ranker", ["ts_rank_cd", "bm25"])
def test_both_query_shapes_rank_alike(client: TestClient, corpus: str, ranker: str) -> None:
    """Without a filter the lexical leg collects its matches first (13.4)."""
    client.post(f"/collections/{COLL}/index:refresh-stats", headers=h(corpus))
    put(client, corpus, "charm", "# Quarkonia\n\nBottomonium lifetime.\n", {"year": 1997})
    everything = {"year": {"from": 1900}}

    def hits(query: str, **kw: Any) -> list[tuple[str, float]]:
        r = search(client, corpus, query=query, mode="lex", lex_ranker=ranker, explain=True, **kw)
        assert r.status_code == 200, r.text
        assert all(x["scores"]["lex_ranker"] == ranker for x in r.json()["hits"])
        return [(x["chunk_id"], x["scores"]["lex"]) for x in r.json()["hits"]]

    for query in ("lifetime", "charm lifetime peak", '"b lifetime"', "lifetime -charm", "the"):
        assert hits(query) == hits(query, filters=everything), query
    assert len(hits("charm lifetime peak")) > 1
    assert hits("bottomonium") == []  # the new version is not served yet, in either shape


def test_only_the_served_version_is_searched(client: TestClient, corpus: str) -> None:
    put(client, corpus, "charm", "# Quarkonia\n\nA new text about bottomonium.\n", {"year": 1997})
    # the index keeps serving the old version until the new one has vectors
    assert lex(client, corpus, "charm") == ["charm"]
    assert lex(client, corpus, "bottomonium") == []
    drain(client)
    assert lex(client, corpus, "charm") == []
    assert lex(client, corpus, "bottomonium") == ["charm"]


# vector leg ---------------------------------------------------------------------------------


def test_vector_leg_hnsw_and_exact(client: TestClient, corpus: str) -> None:
    hits, exact = vec(client, corpus, "charm quark lifetime peak")
    assert hits[0] == "charm"
    assert not exact
    hits, exact = vec(client, corpus, "charm quark lifetime peak", filters={"year": [1995]})
    assert (hits, exact) == (["b-life"], True)


def test_vector_leg_after_a_rebuild(client: TestClient, corpus: str) -> None:
    """A search that read the index before a rebuild gets no hits from the new vectors."""
    svc = client.app.state.service  # type: ignore[attr-defined]

    async def body(conn: AsyncConnection[Any], sc: scope_mod.Scope) -> legs.LegResult:
        qv = await legs.QueryVectors(10).get(svc.embedders["bow"], "charm")
        old = replace(sc.targets[0].index, revision=0)
        return await legs.vector(conn, svc.config, old, qv, sc.filter, 10)

    res = in_scope(client, corpus, body)
    assert res.hits == []
    assert "rebuilt during the search" in res.notes[0]


EXACT_OFF: dict[str, Any] = {
    "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": {"bow": MODEL}},
    "index": {
        "defaults": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@latest"}
    },
    "search": {"vec": {"exact_max": 0}},  # HNSW with the iterative scan even with a filter
}


@pytest.mark.parametrize("config_overrides", [EXACT_OFF])
def test_vector_leg_iterative_scan_with_a_filter(client: TestClient, corpus: str) -> None:
    hits, exact = vec(client, corpus, "charm quark lifetime peak", filters={"year": [1995]})
    assert (hits, exact) == (["b-life"], False)


# scope ------------------------------------------------------------------------------------


def test_scope(client: TestClient, corpus: str, run_cli: Cli) -> None:
    async def names(conn: AsyncConnection[Any], sc: scope_mod.Scope) -> list[str]:
        return [t.collection for t in sc.targets]

    assert in_scope(client, corpus, names, collections=["delphi/*"]) == [COLL]
    assert in_scope(client, corpus, names, collections=["other/*"]) == []
    with pytest.raises(ScopeError) as info:
        in_scope(client, corpus, names, collections=["missing"])
    assert info.value.status == 404
    outsider = token_for(run_cli, "eve")
    assert in_scope(client, outsider, names) == []
    with pytest.raises(ScopeError):
        in_scope(client, outsider, names, collections=[COLL])  # unreadable is nonexistent


# POST /search (11.3, 13.6, 13.9) ----------------------------------------------------------


def search(client: TestClient, token: str, **body: Any) -> Any:
    return client.post("/search", json=body, headers=h(token))


def test_search_hybrid(client: TestClient, corpus: str) -> None:
    r = search(client, corpus, query="charm quark lifetime", explain=True)
    assert r.status_code == 200, r.text
    body = r.json()
    top = body["hits"][0]
    assert (top["doc_id"], top["collection"]) == ("charm", COLL)
    assert top["lines"][0] <= top["snippet"]["lines"][0] <= top["snippet"]["lines"][1]
    assert "charm" in top["snippet"]["text"].lower()
    s = top["scores"]
    assert s["lex"] > 0
    assert s["vector"] > 0
    assert s["rerank"] is None
    assert s["lex_ranker"] == "ts_rank_cd"
    assert s["final"] == s["rrf"]
    assert {x["leg"] for x in top["ranks"]} == {"lex", "vec"}
    assert body["legs"] == {"lex": "ok", "vec": "ok"}
    assert body["queries"]["lex"] == [{"text": "charm quark lifetime", "weight": 2.0,
                                       "source": "original", "expanded": False}]  # fmt: skip
    assert set(body["indexes"][COLL]) == {"chunker_version", "fingerprint", "normaliser_version"}
    assert body["stages"] == {"expansion": "off", "hit_expansion": "off", "rerank": "off"}
    assert set(body["timings_ms"]) >= {"scope", "embed", "legs", "fuse", "results", "total"}
    assert len({h_["doc_id"] for h_ in body["hits"]}) == len(body["hits"])  # one chunk each


def test_search_modes_and_agent_queries(client: TestClient, corpus: str) -> None:
    body = search(client, corpus, query="lifetime", mode="lex").json()
    assert body["legs"] == {"lex": "ok", "vec": "off"}
    assert all(x["scores"]["vector"] is None for x in body["hits"])
    body = search(client, corpus, vec=["strong coupling event shapes"], mode="vec").json()
    assert body["hits"][0]["doc_id"] == "alphas"
    assert body["hits"][0]["scores"]["lex"] is None
    r = search(client, corpus, lex=["lifetime"], mode="vec")
    assert (r.status_code, r.json()["error"]) == (422, "nothing_to_search")
    body = search(client, corpus, lex=["lifetime"], vec=["b quark"],
                  filters={"kind": "note"}).json()  # fmt: skip
    assert [x["doc_id"] for x in body["hits"]] == ["b-life"]


def test_search_fields_text_and_stages(client: TestClient, corpus: str) -> None:
    body = search(client, corpus, lex=["αs"], fields=["year", "source"], text="full",
                  rerank=True, expand=True).json()  # fmt: skip
    hit = next(x for x in body["hits"] if x["doc_id"] == "alphas")
    assert hit["fields"] == {"year": 1999, "source": None}
    assert hit["text"].startswith("# Strong coupling")
    assert "snippet" not in hit
    assert body["stages"]["rerank"] == "unavailable"
    assert body["stages"]["expansion"] == "off"  # agent queries are never expanded
    r = search(client, corpus, query="x", fields=["nope"])
    assert (r.status_code, r.json()["error"]) == (422, "invalid_field")
    assert search(client, corpus, query="x", limit=51).status_code == 422
    assert search(client, corpus, hyde="only a passage").status_code == 422
    assert client.post("/search", json={"query": "x"}).status_code == 401


def test_search_without_the_model(client: TestClient, corpus: str) -> None:
    client.app.state.service.embedders["bow"].available = False  # type: ignore[attr-defined]
    body = search(client, corpus, query="charm lifetime").json()
    assert body["legs"]["vec"] == "failed"
    assert body["vector_unavailable"] == {COLL: "model bow is not available"}
    assert body["hits"][0]["doc_id"] == "charm"  # the lexical leg alone
    r = search(client, corpus, query="charm", mode="vec")
    assert (r.status_code, r.json()["error"]) == (503, "model_unavailable")


def test_a_slow_query_embedding_leaves_the_search_lexical(
    client: TestClient, corpus: str, embedders: dict[str, Any]
) -> None:
    svc = client.app.state.service  # type: ignore[attr-defined]
    quick = svc.config.search.model_copy(
        update={"embed": QueryEmbedConfig(timeout_ms=100, second_try_ms=20)}
    )
    svc.config = svc.config.model_copy(update={"search": quick})
    calls = 0

    async def hang(texts: Sequence[str]) -> list[list[float]]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(60)
        raise AssertionError

    embedders["bow"].embed = hang
    r = client.post("/search", json={"query": "silicon tracker"}, headers=h(corpus))
    assert r.status_code == 200, r.text
    assert r.json()["vector_unavailable"] == {COLL: "embedding failed: timed out"}
    assert calls == 2
    r = client.post("/search", json={"query": "silicon", "mode": "vec"}, headers=h(corpus))
    assert (r.status_code, r.json()["error"]) == (503, "model_unavailable")
