"""BM25 statistics of `tsvector` indexes (docs/spec.md 6.3, 6.5).

Per index: `df` per lexeme over the served chunks, their number and mean `lex_len`, and
the basis the refresh saw. A refresh replaces the rows in one transaction, so a search
sees the old or the new statistics. Replicas share the work through an advisory lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg_pool import AsyncConnectionPool

from pg_retrieve.config import Config

log = logging.getLogger("pg_retrieve.stats")

LOCK_CLASS = 0x6C6578  # "lex": the first key of the advisory lock, the index id the second

_SERVED = (
    "SELECT c.tsv, c.lex_len FROM chunks c JOIN document_index_state s"
    " ON s.document_id = c.document_id AND s.index_id = c.index_id"
    " AND s.version = c.doc_version WHERE c.index_id = {} AND c.tsv IS NOT NULL"
)
_BASIS = sql.SQL(
    "SELECT count(*) || ':' || coalesce(max(updated_at)::text, '-') FROM document_index_state"
    " WHERE index_id = {} AND version IS NOT NULL"
)


@dataclass(frozen=True)
class Stats:
    n_chunks: int
    avg_len: float
    refreshed_at: datetime


async def get(conn: AsyncConnection[Any], index_id: int) -> Stats | None:
    cur = await conn.execute(
        "SELECT n_chunks, avg_len, refreshed_at FROM lex_index_stats WHERE index_id = %s",
        (index_id,),
    )
    row = await cur.fetchone()
    return None if row is None else Stats(int(row[0]), float(row[1]), row[2])


async def refresh(conn: AsyncConnection[Any], index_id: int, timeout_s: int) -> bool:
    """Replace the statistics of one index in the caller's transaction.

    Returns False, changing nothing, when another session holds the index's lock.
    """
    cur = await conn.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", (LOCK_CLASS, index_id))
    row = await cur.fetchone()
    if row is None or not row[0]:
        return False
    await conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{timeout_s}s",))
    basis = await _basis(conn, index_id)
    served = sql.SQL(_SERVED).format(sql.Literal(index_id)).as_string(conn)
    await conn.execute("DELETE FROM lex_term_stats WHERE index_id = %s", (index_id,))
    await conn.execute(
        "INSERT INTO lex_term_stats (index_id, lexeme, df) SELECT %s, word, ndoc FROM ts_stat(%s)",
        (index_id, f"SELECT tsv FROM ({served}) x"),
    )
    await conn.execute(
        sql.SQL(
            "INSERT INTO lex_index_stats (index_id, n_chunks, avg_len, refreshed_at, basis)"
            " SELECT {id}, count(*), coalesce(avg(lex_len), 0), now(), {basis}"
            " FROM (" + _SERVED + ") x"
            " ON CONFLICT (index_id) DO UPDATE SET n_chunks = EXCLUDED.n_chunks,"
            " avg_len = EXCLUDED.avg_len, refreshed_at = EXCLUDED.refreshed_at,"
            " basis = EXCLUDED.basis"
        ).format(sql.Literal(index_id), id=sql.Literal(index_id), basis=sql.Literal(basis))
    )
    return True


async def forget(conn: AsyncConnection[Any], index_id: int) -> None:
    """Drop the statistics, when a rebuild removes the data they describe (3.5). The lock
    waits for a refresh in progress, which would otherwise store them again."""
    await conn.execute("SELECT pg_advisory_xact_lock(%s, %s)", (LOCK_CLASS, index_id))
    await conn.execute("DELETE FROM lex_term_stats WHERE index_id = %s", (index_id,))
    await conn.execute("DELETE FROM lex_index_stats WHERE index_id = %s", (index_id,))


async def _basis(conn: AsyncConnection[Any], index_id: int) -> str:
    cur = await conn.execute(_BASIS.format(sql.Literal(index_id)))
    row = await cur.fetchone()
    return str(row[0]) if row else "0:-"


async def due(conn: AsyncConnection[Any], interval_s: int) -> list[int]:
    """Indexes on `tsvector` storage whose statistics are missing or stale (6.5)."""
    cur = await conn.execute(
        "SELECT i.id, st.basis, st.refreshed_at < now() - make_interval(secs => %s)"
        " FROM indexes i LEFT JOIN lex_index_stats st ON st.index_id = i.id"
        " WHERE i.lexical_backend = 'tsvector' ORDER BY i.id",
        (interval_s,),
    )
    out: list[int] = []
    for index_id, stored, old_enough in await cur.fetchall():
        basis = await _basis(conn, int(index_id))
        if stored is None:
            if not basis.startswith("0:"):
                out.append(int(index_id))
        elif old_enough and basis != stored:
            out.append(int(index_id))
    return out


async def refresh_due(pool: AsyncConnectionPool, config: Config) -> list[int]:
    """One pass of the task: refresh every due index, each in its own transaction."""
    cfg = config.lexical.bm25
    async with pool.connection() as conn:
        todo = await due(conn, cfg.refresh_interval_s)
    done: list[int] = []
    for index_id in todo:
        async with pool.connection() as conn:
            if await refresh(conn, index_id, cfg.refresh_timeout_s):
                done.append(index_id)
    if done:
        log.info("bm25 statistics refreshed", extra={"indexes": done})
    return done


async def run(pool: AsyncConnectionPool, config: Config, stop: asyncio.Event) -> None:
    """The statistics task of one replica, until stopped."""
    wait = config.lexical.bm25.check_interval_s
    while not stop.is_set():
        try:
            await refresh_due(pool, config)
        except Exception:
            log.exception("bm25 statistics refresh failed")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), wait)
