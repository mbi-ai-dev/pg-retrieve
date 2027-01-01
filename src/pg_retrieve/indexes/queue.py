"""The embedding queue: background work kept in the database (docs/spec.md 10.3).

Rows of `document_index_state` with `queued` true are claimed with `FOR UPDATE SKIP
LOCKED` and a lease, so several replicas share the work and a crashed replica's claims
run out. Each step commits on its own; a taken-over claim resumes where the last stopped.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection, sql
from psycopg_pool import AsyncConnectionPool

from pg_retrieve.config import BackgroundConfig, Config
from pg_retrieve.embedding import (
    Embedder,
    EmbeddingError,
    PermanentEmbeddingError,
    RateLimitedError,
    paused_s,
)
from pg_retrieve.embedding.documents import embed_documents
from pg_retrieve.embedding.inputs import embedding_input
from pg_retrieve.embedding.turns import Pace, background
from pg_retrieve.indexes import fill
from pg_retrieve.indexes.store import Index, by_id

log = logging.getLogger("pg_retrieve.queue")

POLL_S = 2.0
"""How long an idle worker waits before looking for work again."""


@dataclass
class Claim:
    document_id: int
    index_id: int
    revision: int | None = None  # of the index when the work began (3.5)
    version: str | None = None  # of the document when the work began


class Paces:
    """The batch sizes of this process, per embedding model and shared by its workers."""

    def __init__(self, config: Config) -> None:
        self.models = config.models
        self.paces: dict[str, Pace] = {}

    def of(self, name: str, embedder: Embedder) -> Pace:
        if name not in self.paces:
            spec = self.models.embedding.get(name)
            ep = self.models.endpoints.get(spec.endpoint) if spec and spec.endpoint else None
            cfg = ep.background if ep else BackgroundConfig()
            self.paces[name] = Pace(cfg.target_ms, embedder.batch_size)
        return self.paces[name]


async def claim(
    conn: AsyncConnection[Any], lease_s: int, paused: Sequence[str] = ()
) -> Claim | None:
    """The next row. Of indexes whose model is in `paused` only a `pending` one, which has
    work that needs no model: chunks or lexical data."""
    cur = await conn.execute(
        "SELECT document_id, index_id FROM document_index_state"
        " WHERE queued AND (lease_until IS NULL OR lease_until < now())"
        " AND (state = 'pending' OR NOT EXISTS (SELECT 1 FROM indexes i"
        " WHERE i.id = index_id AND i.embed_model = ANY(%s::text[])))"
        " ORDER BY updated_at FOR UPDATE SKIP LOCKED LIMIT 1",
        (list(paused),),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    await conn.execute(
        "UPDATE document_index_state SET lease_until = now() + make_interval(secs => %s)"
        " WHERE document_id = %s AND index_id = %s",
        (lease_s, row[0], row[1]),
    )
    return Claim(int(row[0]), int(row[1]))


async def work_once(
    pool: AsyncConnectionPool,
    config: Config,
    embedders: Mapping[str, Embedder],
    stop: asyncio.Event | None = None,
    paces: Paces | None = None,
) -> bool:
    """Claim and process one row; False when there was nothing to do."""
    paused = [name for name, e in embedders.items() if paused_s(e)]
    async with pool.connection() as conn:
        c = await claim(conn, config.ingest.lease_s, paused)
    if c is None:
        return False
    try:
        await process(pool, config, embedders, c, stop, paces or Paces(config))
    except RateLimitedError:  # says nothing about the document: no attempt is used (10.3)
        async with pool.connection() as conn:
            if await _still_ours(conn, c):
                await _lease(conn, c, None)
    except Exception as exc:
        await _failed(pool, config, c, exc)
    return True


async def process(
    pool: AsyncConnectionPool,
    config: Config,
    embedders: Mapping[str, Embedder],
    c: Claim,
    stop: asyncio.Event | None,
    paces: Paces,
) -> None:
    """Do what is missing for one document. A document or an index that changed since the
    work began ends it: the change has reset the row, and the next claim starts over.
    When the service stops, the rest is given back after the current batch."""
    async with pool.connection() as conn:
        doc = await fill.lock_document(conn, c.document_id, share=True)
        index = await by_id(conn, c.index_id, "share")
        if index is None or doc is None:
            return
        c.revision, c.version = index.revision, doc.version
        st = await fill.lock_state(conn, index.id, doc.id)
        have = await fill.chunks_present(conn, index, doc)
        if st.server_fill and (st.n_chunks is None or have.chunks < st.n_chunks):
            await fill.chunk_document(conn, index, doc)
        await fill.rebuild_lexical(conn, index, doc)
        state = await fill.settle(conn, index, doc)
        if state == "ready" or not st.server_fill or not fill.can_call(index, embedders):
            await _done(conn, c)
            return
    assert index.embed_model is not None
    embedder = embedders[index.embed_model]
    pace = paces.of(index.embed_model, embedder)
    context = bool(index.chunker_options.get("context_header", False))
    while True:
        async with pool.connection() as conn:
            if not await _unchanged(conn, doc, index):
                return
            rows = await _without_vectors(conn, index, doc, pace.size)
        if not rows:
            break
        texts = [
            embedding_input(embedder.document_prefix, doc.title, hp, text, context)
            for _, hp, text in rows
        ]
        with background() as job:  # gives way to searches (14.3)
            try:
                embedded = await embed_documents(embedder, texts)
            except (PermanentEmbeddingError, RateLimitedError):
                raise
            except EmbeddingError:
                pace.slower(len(texts))
                raise
        pace.done(len(texts), job.longest)
        if any(len(e.vector) != index.embed_dim for e in embedded):
            raise PermanentEmbeddingError(
                f"the model returned a vector that is not of dimension {index.embed_dim}"
            )
        async with pool.connection() as conn:
            if not await _unchanged(conn, doc, index):
                return
            await fill.insert_vectors(
                conn,
                index,
                doc.id,
                [
                    (row_id, e.vector, e.truncated)
                    for (row_id, _, _), e in zip(rows, embedded, strict=True)
                ],
            )
            stopping = stop is not None and stop.is_set()
            await _lease(conn, c, None if stopping else config.ingest.lease_s)
        if stopping:
            return
    async with pool.connection() as conn:
        if not await _unchanged(conn, doc, index):
            return
        if await fill.settle(conn, index, doc) == "ready":
            await _done(conn, c)


async def _unchanged(conn: AsyncConnection[Any], doc: fill.Doc, index: Index) -> bool:
    """Whether both are as the work began with; they stay so until the transaction ends."""
    now = await fill.lock_document(conn, doc.id, share=True)
    if now is None or now.version != doc.version:
        return False
    current = await by_id(conn, index.id, "share")
    return current is not None and current.revision == index.revision


async def _without_vectors(
    conn: AsyncConnection[Any], index: Index, doc: fill.Doc, limit: int
) -> list[tuple[int, list[str], str]]:
    cur = await conn.execute(
        sql.SQL(
            "SELECT c.id, c.heading_path, c.text FROM chunks c"
            " LEFT JOIN {} v ON v.chunk_row_id = c.id"
            " WHERE c.index_id = %s AND c.document_id = %s AND c.doc_version = %s"
            " AND v.chunk_row_id IS NULL ORDER BY c.seq LIMIT %s"
        ).format(index.vector_table),
        (index.id, doc.id, doc.version, limit),
    )
    return [(int(r[0]), list(r[1]), str(r[2])) for r in await cur.fetchall()]


async def _lease(conn: AsyncConnection[Any], c: Claim, lease_s: int | None) -> None:
    """Renew the claim, or give the row back for the next one to go on with."""
    await conn.execute(
        "UPDATE document_index_state SET lease_until = now() + make_interval(secs => %s)"
        " WHERE document_id = %s AND index_id = %s AND queued",
        (lease_s, c.document_id, c.index_id),
    )


async def _done(conn: AsyncConnection[Any], c: Claim) -> None:
    await conn.execute(
        "UPDATE document_index_state SET queued = false, lease_until = NULL, attempts = 0"
        " WHERE document_id = %s AND index_id = %s",
        (c.document_id, c.index_id),
    )


async def _still_ours(conn: AsyncConnection[Any], c: Claim) -> bool:
    """False when a write or a rebuild has reset the row since the work began."""
    doc = await fill.lock_document(conn, c.document_id, share=True)
    index = await by_id(conn, c.index_id, "share")
    if doc is None or c.version not in (None, doc.version):
        return False
    return index is not None and c.revision in (None, index.revision)


async def _failed(pool: AsyncConnectionPool, config: Config, c: Claim, exc: Exception) -> None:
    """Retry later with a doubling delay, or give up with `failed` (10.3)."""
    message = f"{type(exc).__name__}: {exc}"[:1000]
    give_up = config.ingest.max_attempts if isinstance(exc, PermanentEmbeddingError) else None
    async with pool.connection() as conn:
        if not await _still_ours(conn, c):
            return
        await conn.execute(
            "UPDATE document_index_state SET attempts = coalesce(%s, attempts + 1),"
            " error = %s, updated_at = now(),"
            " lease_until = now() + make_interval(secs => %s * 2 ^ attempts)"
            " WHERE document_id = %s AND index_id = %s",
            (give_up, message, config.ingest.retry_base_s, c.document_id, c.index_id),
        )
        await conn.execute(
            "UPDATE document_index_state SET state = 'failed', queued = false,"
            " lease_until = NULL WHERE document_id = %s AND index_id = %s AND attempts >= %s",
            (c.document_id, c.index_id, config.ingest.max_attempts),
        )
    log.warning(
        "queue work failed",
        extra={"document_id": c.document_id, "index_id": c.index_id, "error": message},
    )


async def run(
    pool: AsyncConnectionPool,
    config: Config,
    embedders: Mapping[str, Embedder],
    stop: asyncio.Event,
    paces: Paces,
) -> None:
    """One worker: process rows until stopped, waiting when there is nothing to do."""
    while not stop.is_set():
        try:
            busy = await work_once(pool, config, embedders, stop, paces)
        except Exception:
            log.exception("queue worker error")
            busy = False
        if not busy:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_S)
