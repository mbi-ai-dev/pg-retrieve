"""The lexical and the vector leg: one ranked list per query and index (docs/spec.md 13.4, 13.5).

Both read chunks through `document_index_state`, so only the version an index serves is
searched (9.3), and apply the filter predicate in the same statement, before ranking.
Each leg runs in its own transaction with the database timeout of 13.10. Statements are
composed with every value as a literal and run without parameters, so a `%` in a query
or a filter value is never read as a placeholder.
"""

from __future__ import annotations

import math
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg.errors import LockNotAvailable, UndefinedTable

from pg_retrieve.config import Config
from pg_retrieve.embedding import Embedder
from pg_retrieve.embedding.inputs import document_prefix
from pg_retrieve.embedding.second_try import embed_query
from pg_retrieve.indexes import stats
from pg_retrieve.indexes.store import Index
from pg_retrieve.search.filters import Predicate
from pg_retrieve.search.lexquery import LexQuery

_SERVED = (
    " JOIN document_index_state s ON s.document_id = c.document_id"
    " AND s.index_id = c.index_id AND s.version = c.doc_version"
    " JOIN documents d ON d.id = c.document_id"
)
_VECTOR_TYPE = re.compile(r"^(halfvec|vector)\(\d+\)$")
LOCK_WAIT_MS = 500
"""How long the vector leg waits for its table while a rebuild replaces the vectors."""


@dataclass(frozen=True)
class Hit:
    row_id: int  # chunks.id
    chunk_id: str
    document_id: int
    score: float
    rank: int  # from 1


@dataclass
class LegResult:
    hits: list[Hit]
    ranker: str | None = None  # lexical: the ranker that produced the scores
    exact: bool = False  # vector: an exact scan instead of HNSW
    cut_short: bool = False  # vector: fewer hits than asked because the scan stopped
    notes: list[str] = field(default_factory=list)
    stats_at: datetime | None = None  # lexical bm25: when its statistics were refreshed


def _hits(rows: list[Any]) -> list[Hit]:
    return [Hit(int(r[0]), str(r[1]), int(r[2]), float(r[3]), i) for i, r in enumerate(rows, 1)]


async def _local(conn: AsyncConnection[Any], name: str, value: str | int) -> None:
    await conn.execute("SELECT set_config(%s, %s, true)", (name, str(value)))


# lexical (13.4) ----------------------------------------------------------------------------


async def _matching(
    conn: AsyncConnection[Any], index: Index, candidates: sql.Composable, predicate: Predicate
) -> tuple[sql.Composable, sql.Composable]:
    """A `WITH` item and a source of matching chunks as `c`, to join with `_SERVED`.

    The planner expects about one row from that join and would test every chunk of the
    index, reading each tsvector, instead of using the GIN index. Without a filter the
    matches are therefore collected first, with sequential scans disabled, as it does not
    count that reading in their cost either. A filter is better applied first, which the
    plain join does (13.4)."""
    match = sql.SQL("c.index_id = {} AND c.tsv @@ {}").format(sql.Literal(index.id), candidates)
    if predicate.active:
        return sql.SQL(""), sql.SQL("chunks c" + _SERVED + " WHERE {}").format(match)
    await _local(conn, "enable_seqscan", "off")  # for this leg's transaction
    return (
        sql.SQL(
            "matching AS MATERIALIZED (SELECT c.id, c.chunk_id, c.document_id, c.index_id,"
            " c.doc_version, c.tsv, c.lex_len FROM chunks c WHERE {}), "
        ).format(match),
        sql.SQL("matching c" + _SERVED + " WHERE true"),
    )


async def lexical(
    conn: AsyncConnection[Any],
    config: Config,
    index: Index,
    query: LexQuery,
    predicate: Predicate,
    k: int,
    ranker: str = "ts_rank_cd",
) -> LegResult:
    notes: list[str] = []
    await _local(conn, "statement_timeout", config.search.db_timeout_ms)
    if ranker == "bm25":
        st = await stats.get(conn, index.id)
        if st is not None:
            return await _bm25(conn, config, index, query, predicate, k, st)
        # no statistics yet (6.5): ts_rank_cd stands in, and says so
        notes.append("bm25 statistics are not available yet; ranked with ts_rank_cd")
    matching, source = await _matching(conn, index, query.candidates, predicate)
    cur = await conn.execute(
        sql.SQL(
            "WITH {matching}ranked AS (SELECT c.id, c.chunk_id, c.document_id,"
            " ts_rank_cd(c.tsv, {score}) AS score FROM {source}"
            " AND numnode({score}) > 0 AND {filter})"
            " SELECT id, chunk_id, document_id, score FROM ranked"
            " ORDER BY score DESC, chunk_id LIMIT {k}"
        ).format(
            matching=matching,
            source=source,
            k=sql.Literal(k),
            score=query.score,
            filter=predicate.sql,
        )
    )
    return LegResult(_hits(list(await cur.fetchall())), ranker="ts_rank_cd", notes=notes)


async def _bm25(
    conn: AsyncConnection[Any],
    config: Config,
    index: Index,
    query: LexQuery,
    predicate: Predicate,
    k: int,
    st: stats.Stats,
) -> LegResult:
    """BM25 in SQL over the stored tsvector (6.4)."""
    cfg = config.lexical.bm25
    cur = await conn.execute(
        sql.SQL(
            "SELECT l.lexeme, least(coalesce(t.df, 1), {n}) FROM unnest({lexemes}) l(lexeme)"
            " LEFT JOIN lex_term_stats t ON t.index_id = {index} AND t.lexeme = l.lexeme"
        ).format(n=sql.Literal(st.n_chunks), lexemes=query.lexemes, index=sql.Literal(index.id))
    )
    terms = sorted(((str(lx), int(df)) for lx, df in await cur.fetchall()), key=lambda t: t[1])
    if not terms:
        return LegResult([], ranker="bm25", stats_at=st.refreshed_at)
    rare: list[str] = []
    total = 0
    for lexeme, df in terms:  # the rarer terms, while their candidates fit the cap
        if total + df > cfg.max_candidates:
            break
        rare.append(lexeme)
        total += df
    candidates: sql.Composable = query.candidates
    preorder: sql.Composable = sql.SQL("")
    if not rare:  # only very common terms: the full query, pre-ordered and capped
        preorder = sql.SQL(" ORDER BY ts_rank_cd(c.tsv, {}) DESC, c.chunk_id LIMIT {}").format(
            query.score, sql.Literal(cfg.max_candidates)
        )
    elif len(rare) < len(terms):
        candidates = _tsquery(rare)
        if query.constraints is not None:
            candidates = sql.SQL("({} && {})").format(candidates, query.constraints)
    idf = sql.SQL(", ").join(
        sql.SQL("({}, {}::float8)").format(
            sql.Literal(lx), sql.Literal(math.log1p((st.n_chunks - df + 0.5) / (df + 0.5)))
        )
        for lx, df in terms
    )
    matching, source = await _matching(conn, index, candidates, predicate)
    cur = await conn.execute(
        sql.SQL(
            "WITH idf(lexeme, idf) AS (VALUES {idf}), {matching}"
            "cand AS MATERIALIZED (SELECT c.id, c.chunk_id, c.document_id, c.tsv, c.lex_len"
            " FROM {source} AND {filter}{preorder})"
            " SELECT cand.id, cand.chunk_id, cand.document_id,"
            " sum(idf.idf * x.tf * ({k1} + 1)"
            " / (x.tf + {k1} * (1 - {b} + {b} * cand.lex_len / {avg}))) AS score"
            " FROM cand CROSS JOIN LATERAL (SELECT u.lexeme,"
            " coalesce(array_length(u.positions, 1), 1) AS tf FROM unnest(cand.tsv) u) x"
            " JOIN idf ON idf.lexeme = x.lexeme"
            " GROUP BY cand.id, cand.chunk_id, cand.document_id"
            " ORDER BY score DESC, cand.chunk_id LIMIT {k}"
        ).format(
            idf=idf,
            matching=matching,
            source=source,
            filter=predicate.sql,
            preorder=preorder,
            k1=sql.Literal(cfg.k1),
            b=sql.Literal(cfg.b),
            avg=sql.Literal(st.avg_len or 1.0),
            k=sql.Literal(k),
        )
    )
    return LegResult(_hits(list(await cur.fetchall())), ranker="bm25", stats_at=st.refreshed_at)


def _tsquery(lexemes: list[str]) -> sql.Composable:
    """The OR of stored lexemes, quoted so no parser or dictionary changes them."""
    quoted = " | ".join("'" + lx.replace("\\", "\\\\").replace("'", "''") + "'" for lx in lexemes)
    return sql.SQL("{}::tsquery").format(sql.Literal(quoted))


# vector (13.5) ------------------------------------------------------------------------------


async def _hold_vectors(conn: AsyncConnection[Any], index: Index, wait_ms: int) -> bool:
    """Keep the vector table as it is until the transaction ends; False when a rebuild has
    it or removed it. What is read of the index afterwards stays true (3.5)."""
    try:
        async with conn.transaction():
            await _local(conn, "lock_timeout", wait_ms)
            await conn.execute(
                sql.SQL("LOCK TABLE {} IN ACCESS SHARE MODE").format(index.vector_table)
            )
            await _local(conn, "lock_timeout", 0)
    except (LockNotAvailable, UndefinedTable):
        return False
    return True


async def vector_type(conn: AsyncConnection[Any], index: Index) -> str | None:
    """The column type of the index's vectors, such as `halfvec(768)`, or None when the
    index was rebuilt since it was read: the query vector may be of another model (3.5)."""
    cur = await conn.execute(
        "SELECT format_type(atttypid, atttypmod) FROM pg_attribute"
        " WHERE attrelid = to_regclass(%s) AND attname = 'embedding'"
        " AND EXISTS (SELECT 1 FROM indexes WHERE id = %s AND revision = %s)",
        (f"chunk_vectors_{index.id}", index.id, index.revision),
    )
    row = await cur.fetchone()
    return str(row[0]) if row is not None and _VECTOR_TYPE.match(str(row[0])) else None


async def vector(
    conn: AsyncConnection[Any],
    config: Config,
    index: Index,
    query_vector: list[float],
    predicate: Predicate,
    k: int,
) -> LegResult:
    cfg = config.search.vec
    timeout = config.search.db_timeout_ms
    await _local(conn, "statement_timeout", timeout)
    held = await _hold_vectors(conn, index, max(1, min(LOCK_WAIT_MS, timeout // 2)))
    vtype = await vector_type(conn, index) if held else None
    if vtype is None:
        return LegResult([], notes=["an index was rebuilt during the search; no vector hits"])
    q = sql.SQL("({}::real[])::{}").format(sql.Literal(query_vector), sql.SQL(vtype))
    exact = predicate.active and await _estimate(conn, index, predicate) <= cfg.exact_max
    if exact:
        cur = await conn.execute(
            sql.SQL(
                "WITH cand AS MATERIALIZED (SELECT c.id, c.chunk_id, c.document_id"
                " FROM chunks c" + _SERVED + " WHERE c.index_id = {index} AND {filter})"
                " SELECT cand.id, cand.chunk_id, cand.document_id, 1 - (v.embedding <=> {q})"
                " FROM cand JOIN {table} v ON v.chunk_row_id = cand.id"
                " ORDER BY v.embedding <=> {q}, cand.chunk_id LIMIT {k}"
            ).format(
                index=sql.Literal(index.id),
                k=sql.Literal(k),
                filter=predicate.sql,
                q=q,
                table=index.vector_table,
            )
        )
        return LegResult(_hits(list(await cur.fetchall())), exact=True)

    await _local(conn, "hnsw.ef_search", cfg.ef_search)
    await _local(conn, "hnsw.iterative_scan", "relaxed_order")
    await _local(conn, "hnsw.max_scan_tuples", cfg.max_scan_tuples)
    # The served-version and filter test is a scalar subquery with LIMIT 1, which the
    # planner cannot flatten into a join: joined, it sorts every candidate instead of
    # walking the HNSW index (measured 2026-12-02: 103 ms against 3 ms for 20k vectors).
    cur = await conn.execute(
        sql.SQL(
            "SELECT c.id, c.chunk_id, c.document_id, 1 - h.dist FROM ("
            " SELECT v.chunk_row_id, v.embedding <=> {q} AS dist FROM {table} v"
            " WHERE (SELECT true FROM chunks c" + _SERVED + " WHERE c.id = v.chunk_row_id"
            " AND {filter} LIMIT 1)"
            " ORDER BY v.embedding <=> {q} LIMIT {k}) h"
            " JOIN chunks c ON c.id = h.chunk_row_id"
            " ORDER BY h.dist, c.chunk_id"  # relaxed order: sort again by exact distance
        ).format(k=sql.Literal(k), filter=predicate.sql, q=q, table=index.vector_table)
    )
    hits = _hits(list(await cur.fetchall()))
    cut_short = False
    if len(hits) < k:
        cut_short = await _eligible(conn, index, predicate) > len(hits)
    return LegResult(hits, cut_short=cut_short)


async def _estimate(conn: AsyncConnection[Any], index: Index, predicate: Predicate) -> int:
    """Chunks the filter leaves, from the documents it matches (13.5)."""
    cur = await conn.execute(
        sql.SQL(
            "SELECT coalesce(sum(s.n_chunks), 0) FROM document_index_state s"
            " JOIN documents d ON d.id = s.document_id"
            " WHERE s.index_id = {} AND s.version IS NOT NULL AND {}"
        ).format(sql.Literal(index.id), predicate.sql)
    )
    row = await cur.fetchone()
    return int(row[0]) if row else 0


async def _eligible(conn: AsyncConnection[Any], index: Index, predicate: Predicate) -> int:
    cur = await conn.execute(
        sql.SQL(
            "SELECT count(*) FROM {} v JOIN chunks c ON c.id = v.chunk_row_id"
            + _SERVED
            + " WHERE {}"
        ).format(index.vector_table, predicate.sql)
    )
    row = await cur.fetchone()
    return int(row[0]) if row else 0


# query vectors (13.3) -----------------------------------------------------------------------


class QueryVectors:
    """Query embeddings, cached by fingerprint, prefix and text.

    The prefix is the model's query prefix, or its document prefix for a `hyde` passage.
    """

    def __init__(self, size: int) -> None:
        self.size = size
        self.cache: OrderedDict[tuple[str, str, str], list[float]] = OrderedDict()

    async def get(
        self,
        embedder: Embedder,
        text: str,
        *,
        passage: bool = False,
        second_try_s: float | None = None,
    ) -> list[float]:
        prefix = (
            document_prefix(embedder.document_prefix, None) if passage else embedder.query_prefix
        )
        key = (embedder.fingerprint, prefix, text)
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        vec = (await embed_query(embedder, [prefix + text], second_try_s))[0]
        if self.size:
            self.cache[key] = vec
            while len(self.cache) > self.size:
                self.cache.popitem(last=False)
        return vec
