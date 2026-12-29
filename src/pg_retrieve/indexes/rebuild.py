"""Changing the settings of an index and recomputing what depends on them (docs/spec.md 3.5).

One transaction stores the new settings and removes what they invalidate; the queue
(10.3) or a worker (10.4) fills in what is missing. Everything that writes chunks,
vectors or lexical data holds the index row in `share` while it does, so nothing made
with the old settings can arrive afterwards.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from psycopg import AsyncConnection, sql

from pg_retrieve.config import Config
from pg_retrieve.indexes import stats, store
from pg_retrieve.indexes.store import Index, Resolved

TIMEOUT_S = 1800
"""The statement timeout of a rebuild: deleting many chunks outlasts a request's."""


@dataclass(frozen=True)
class Rebuilt:
    index: Index
    changed: bool
    removed: list[str]
    affected: int  # documents that are not ready because of it


async def rebuild(
    conn: AsyncConnection[Any],
    config: Config,
    collection_id: int,
    given: dict[str, Any],
    *,
    server_fill: bool = True,
) -> Rebuilt:
    """Apply `given` (names of `store.FIELDS`) over the stored settings."""
    await conn.execute("SELECT set_config('statement_timeout', %s, true)", (f"{TIMEOUT_S}s",))
    old = await store.get(conn, collection_id, "rebuild")
    new = await store.resolve(
        conn,
        config,
        collection_id,
        _settings(old, given),
        None if "lexicon" in given else old.lexicon_id,
    )
    if _stored(old) == _wanted(new):
        return Rebuilt(old, False, [], 0)
    await conn.execute(
        "UPDATE indexes SET chunker = %s, chunker_version = %s, chunker_options = %s,"
        " embed_model = %s, embed_fingerprint = %s, embed_dim = %s, normaliser = %s,"
        " normaliser_version = %s, lexicon_id = %s, lexical_backend = %s,"
        " revision = revision + 1 WHERE id = %s",
        (*store.columns(new), old.id),
    )
    chunks = new.chunker_version != old.chunker_version
    fingerprint = None if new.embed is None else new.embed["fingerprint"]
    vectors = chunks or fingerprint != old.fingerprint
    lexical = chunks or (new.normaliser, new.normaliser_version, new.lexical_backend) != (
        old.normaliser,
        old.normaliser_version,
        old.lexical_backend,
    )
    affected = 0
    if vectors or lexical:
        await _remove(conn, old.id, chunks=chunks, lexical=lexical)
        affected = await _restate(conn, old.id, new.embed_dim is not None, vectors, server_fill)
    if vectors:  # last: from here until the commit, searches wait for the table
        await _replace_vectors(conn, config, old, new)
    removed = [
        name
        for name, gone in (
            ("chunks", chunks),
            ("vectors", vectors and old.embed_dim is not None),
            ("lexical", lexical),
        )
        if gone
    ]
    return Rebuilt(await store.get(conn, collection_id), True, removed, affected)


def _settings(old: Index, given: dict[str, Any]) -> dict[str, Any]:
    kept: dict[str, Any] = {
        "chunker": old.chunker,
        "chunker_options": old.chunker_options,
        "embedding": old.embed_model,
        "normaliser": old.normaliser,
        "lexicon": old.lexicon,
        "lexical_backend": old.lexical_backend,
    }
    if given.get("chunker", old.chunker) != old.chunker:
        kept["chunker_options"] = {}  # the stored ones belong to the other chunker
    return {**kept, **given}


def _stored(i: Index) -> tuple[Any, ...]:
    return (
        i.chunker, i.chunker_version, i.chunker_options, i.embed_model, i.embed,
        i.normaliser, i.normaliser_version, i.lexicon_id, i.lexical_backend,
    )  # fmt: skip


def _wanted(r: Resolved) -> tuple[Any, ...]:
    return (
        r.chunker, r.chunker_version, r.chunker_options, r.embed_model, r.embed,
        r.normaliser, r.normaliser_version, r.lexicon_id, r.lexical_backend,
    )  # fmt: skip


async def _remove(
    conn: AsyncConnection[Any], index_id: int, *, chunks: bool, lexical: bool
) -> None:
    """Delete chunks, all of them or those of documents that are not served in their
    current version, and the lexical data of the ones that stay."""
    which = sql.SQL("true" if chunks else "s.version IS DISTINCT FROM d.version")
    # ids that were served are remembered, as when a new version replaces them (9.3)
    await conn.execute(
        sql.SQL(
            "INSERT INTO chunk_history (index_id, chunk_id, collection_id, doc_id, version,"
            " line_start, line_end)"
            " SELECT c.index_id, c.chunk_id, d.collection_id, d.doc_id, c.doc_version,"
            " c.line_start, c.line_end FROM chunks c"
            " JOIN document_index_state s ON s.document_id = c.document_id"
            " AND s.index_id = c.index_id AND s.version = c.doc_version"
            " JOIN documents d ON d.id = c.document_id WHERE c.index_id = %s AND {}"
            " ON CONFLICT (index_id, chunk_id) DO UPDATE SET superseded_at = now()"
        ).format(which),
        (index_id,),
    )
    await conn.execute(
        sql.SQL(
            "DELETE FROM chunks c USING document_index_state s, documents d"
            " WHERE c.index_id = %s AND s.index_id = c.index_id"
            " AND s.document_id = c.document_id AND d.id = c.document_id AND {}"
        ).format(which),
        (index_id,),
    )
    await conn.execute(
        sql.SQL(
            "UPDATE document_index_state s SET version = NULL, n_chunks = NULL"
            " FROM documents d WHERE d.id = s.document_id AND s.index_id = %s AND {}"
        ).format(which),
        (index_id,),
    )
    if lexical:
        await conn.execute(
            "UPDATE chunks SET tsv = NULL, lex_len = NULL WHERE index_id = %s", (index_id,)
        )
        await stats.forget(conn, index_id)


async def _replace_vectors(
    conn: AsyncConnection[Any], config: Config, old: Index, new: Resolved
) -> None:
    vtype = config.index.vector_type
    if new.embed_dim is None:
        await store.drop_vector_table(conn, old.id)
    elif old.embed_dim is None:
        await store.create_vector_table(conn, old.id, new.embed_dim, vtype)
    else:
        await store.reset_vector_table(conn, old.id, new.embed_dim, vtype)


async def _restate(
    conn: AsyncConnection[Any], index_id: int, embedded: bool, vectors: bool, server_fill: bool
) -> int:
    """The state of every document after the removal, as `fill.settle` would find it, and
    the queue rows for the server's part; returns how many are not ready. With `vectors`
    they all go, but later, so the table is not read."""
    joined = embedded and not vectors
    cur = await conn.execute(
        sql.SQL(
            "WITH have AS (SELECT s.document_id, count(c.id) AS present, count(c.tsv) AS lex,"
            " count({vec}) AS vec FROM document_index_state s"
            " LEFT JOIN chunks c ON c.document_id = s.document_id AND c.index_id = s.index_id"
            " {join} WHERE s.index_id = {id} GROUP BY s.document_id),"
            " want AS (SELECT h.document_id, h.lex < h.present AS no_lex, CASE"
            " WHEN s.n_chunks IS NULL OR h.present < s.n_chunks OR h.lex < h.present"
            " THEN 'pending' WHEN {embedded} AND h.vec < s.n_chunks THEN 'lexical'"
            " ELSE 'ready' END AS state FROM have h JOIN document_index_state s"
            " ON s.document_id = h.document_id AND s.index_id = {id})"
            " UPDATE document_index_state s SET state = w.state,"
            " queued = w.state <> 'ready' AND ({fill} OR w.no_lex), server_fill = {fill},"
            " attempts = 0, error = NULL, lease_until = NULL,"
            " truncated = CASE WHEN {vectors} THEN 0 ELSE s.truncated END, updated_at = now()"
            " FROM want w WHERE w.document_id = s.document_id AND s.index_id = {id}"
            " RETURNING s.state"
        ).format(
            id=sql.Literal(index_id),
            embedded=sql.Literal(embedded),
            fill=sql.Literal(server_fill),
            vectors=sql.Literal(vectors),
            vec=sql.SQL("v.chunk_row_id" if joined else "NULL"),
            join=sql.SQL("LEFT JOIN {} v ON v.chunk_row_id = c.id").format(
                store.vector_table(index_id)
            )
            if joined
            else sql.SQL(""),
        )
    )
    return sum(state != "ready" for (state,) in await cur.fetchall())
