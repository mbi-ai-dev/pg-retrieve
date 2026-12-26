"""Chunks, lexical data and per-document state in the index (docs/spec.md 9.2, 9.3, 10).

Every document has one `document_index_state` row. The functions here keep that row, the
chunks and the served version consistent; callers hold the transaction, and lock the
document, then the index, then the state, always in this order.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row

from pg_retrieve import chunking, lexical
from pg_retrieve.chunking import Chunk, Document
from pg_retrieve.client.hashing import canonical_json
from pg_retrieve.documents.parse import split_frontmatter
from pg_retrieve.documents.positions import Positions
from pg_retrieve.embedding import Embedder
from pg_retrieve.indexes.store import Index, IndexingError, normaliser_for
from pg_retrieve.indexes.store import get as get_index
from pg_retrieve.normalising import Normaliser


def chunk_id(doc_id: str, version: str, chunker_version: str, seq: int) -> str:
    """`c` and 20 hex digits of the SHA-256 of `[doc_id, version, chunker_version, seq]`."""
    body = canonical_json([doc_id, version, chunker_version, seq]).encode()
    return "c" + hashlib.sha256(body).hexdigest()[:20]


@dataclass(frozen=True)
class Doc:
    id: int
    doc_id: str
    collection_id: int
    version: str
    title: str
    text: str
    pages: list[dict[str, int | None]] | None


async def lock_document(conn: AsyncConnection[Any], document_id: int, share: bool) -> Doc | None:
    """The current document, locked against concurrent writes (`FOR SHARE`) or not."""
    lock = " FOR SHARE" if share else ""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, doc_id, collection_id, version, title, text, pages FROM documents"
            " WHERE id = %s" + lock,
            (document_id,),
        )
        r = await cur.fetchone()
    if r is None:
        return None
    return Doc(
        r["id"], r["doc_id"], r["collection_id"], r["version"], r["title"], r["text"], r["pages"]
    )


# chunk rows -------------------------------------------------------------------------------

_INSERT = sql.SQL(
    "INSERT INTO chunks (index_id, document_id, doc_version, seq, chunk_id, part, text,"
    " heading_path, char_start, char_end, line_start, line_end, page_start, page_end,"
    " tsv, lex_len)"
    " SELECT %(index_id)s, %(document_id)s, %(doc_version)s, %(seq)s, %(chunk_id)s, %(part)s,"
    " %(text)s, %(heading_path)s, %(char_start)s, %(char_end)s, %(line_start)s,"
    " %(line_end)s, %(page_start)s, %(page_end)s, v.tsv,"
    " (SELECT coalesce(sum(array_length(positions, 1)), 0) FROM unnest(v.tsv))"
    " FROM (SELECT {tsv} AS tsv) v"
    " ON CONFLICT (index_id, document_id, doc_version, seq) DO NOTHING"
).format(tsv=lexical.TSV)


_RELEX = sql.SQL(
    "UPDATE chunks SET tsv = v.tsv,"
    " lex_len = (SELECT coalesce(sum(array_length(positions, 1)), 0) FROM unnest(v.tsv))"
    " FROM (SELECT {tsv} AS tsv) v WHERE id = %(id)s"
).format(tsv=lexical.TSV)


def _head(index: Index, doc: Doc, heading_path: Sequence[str]) -> str:
    """The title and headings a chunk is found by, besides its text (12.8)."""
    if not index.chunker_options.get("index_headings", True):
        return ""
    return "\n".join([doc.title, *heading_path])


def chunk_row(index: Index, norm: Normaliser, doc: Doc, pos: Positions, c: Chunk) -> dict[str, Any]:
    """One chunk with its id, lines, pages and the two lexical parts (12.8)."""
    line_start, line_end, page_start, page_end = pos.span(c.char_start, c.char_end)
    return {
        "index_id": index.id,
        "document_id": doc.id,
        "doc_version": doc.version,
        "seq": c.seq,
        "chunk_id": chunk_id(doc.doc_id, doc.version, index.chunker_version, c.seq),
        "part": c.part,
        "text": c.text,
        "heading_path": list(c.heading_path),
        "char_start": c.char_start,
        "char_end": c.char_end,
        "line_start": line_start,
        "line_end": line_end,
        "page_start": page_start,
        "page_end": page_end,
        **lexical.parts(norm, _head(index, doc, c.heading_path), c.text),
    }


async def insert_chunks(conn: AsyncConnection[Any], rows: list[dict[str, Any]]) -> None:
    if rows:
        async with conn.cursor() as cur:
            await cur.executemany(_INSERT, rows)


async def chunk_document(conn: AsyncConnection[Any], index: Index, doc: Doc) -> int:
    """Cut the current version with the index's chunker and store it; returns the count."""
    running = chunking.chunker_version(index.chunker, index.chunker_options)
    if running != index.chunker_version:
        raise IndexingError(
            409,
            "chunker_mismatch",
            f"the index was built with {index.chunker_version}, the service has {running}:"
            " rebuild the index",
            expected=index.chunker_version,
        )
    norm = await normaliser_for(conn, index)
    body_start = split_frontmatter(doc.text).body_start
    chunks = chunking.get(index.chunker).chunk(
        Document(doc.text, doc.title, body_start), index.chunker_options
    )
    pos = Positions(doc.text, doc.pages)
    await insert_chunks(conn, [chunk_row(index, norm, doc, pos, c) for c in chunks])
    await conn.execute(
        "UPDATE document_index_state SET n_chunks = coalesce(n_chunks, %s)"
        " WHERE document_id = %s AND index_id = %s",
        (len(chunks), doc.id, index.id),
    )
    return len(chunks)


async def rebuild_lexical(conn: AsyncConnection[Any], index: Index, doc: Doc) -> int:
    """Lexical data for the document's chunks that a rebuild left without (3.5)."""
    cur = await conn.execute(
        "SELECT id, heading_path, text FROM chunks"
        " WHERE index_id = %s AND document_id = %s AND tsv IS NULL ORDER BY seq",
        (index.id, doc.id),
    )
    rows = await cur.fetchall()
    if rows:
        norm = await normaliser_for(conn, index)
        async with conn.cursor() as c:
            await c.executemany(
                _RELEX,
                [
                    {"id": row_id, **lexical.parts(norm, _head(index, doc, path), text)}
                    for row_id, path, text in rows
                ],
            )
    return len(rows)


async def refresh_chunks(
    conn: AsyncConnection[Any], index: Index, doc: Doc, *, retitled: bool
) -> None:
    """Bring what the current version's chunks copy from the document up to date, after a
    write with the same text: the pages, and the title in the lexical data (10.2)."""
    cur = await conn.execute(
        "SELECT id, char_start, char_end, page_start, page_end FROM chunks"
        " WHERE index_id = %s AND document_id = %s AND doc_version = %s",
        (index.id, doc.id, doc.version),
    )
    pos = Positions(doc.text, doc.pages)
    moved = []
    for row_id, start, end, *stored in await cur.fetchall():
        pages = pos.span(start, end)[2:]
        if pages != tuple(stored):
            moved.append((*pages, row_id))
    if moved:
        async with conn.cursor() as c:
            await c.executemany(
                "UPDATE chunks SET page_start = %s, page_end = %s WHERE id = %s", moved
            )
    if retitled and _head(index, doc, ()):
        await conn.execute(
            "UPDATE chunks SET tsv = NULL, lex_len = NULL"
            " WHERE index_id = %s AND document_id = %s AND doc_version = %s",
            (index.id, doc.id, doc.version),
        )
        await rebuild_lexical(conn, index, doc)


async def insert_vectors(
    conn: AsyncConnection[Any],
    index: Index,
    document_id: int,
    rows: list[tuple[int, list[float], bool]],
) -> None:
    """Store `(chunk row id, vector, truncated)`. A chunk that has a vector keeps it, so
    a truncated one is counted once, with the vector that is stored (12.8)."""
    insert = sql.SQL(
        "INSERT INTO {} (chunk_row_id, embedding) VALUES (%s, %s::real[]) ON CONFLICT DO NOTHING"
    ).format(index.vector_table)
    truncated = 0
    async with conn.cursor() as cur:
        whole = [(row_id, v) for row_id, v, cut in rows if not cut]
        if whole:
            await cur.executemany(insert, whole)
        for row_id, v, cut in rows:
            if cut:
                await cur.execute(insert, (row_id, v))
                truncated += cur.rowcount
    if truncated:
        await conn.execute(
            "UPDATE document_index_state SET truncated = truncated + %s"
            " WHERE document_id = %s AND index_id = %s",
            (truncated, document_id, index.id),
        )


# state and the served version (9.3, 10.3) --------------------------------------------------


@dataclass(frozen=True)
class State:
    version: str | None  # served
    state: str
    n_chunks: int | None
    queued: bool
    server_fill: bool  # the queue chunks and embeds, not only lexical data (3.5)


async def lock_state(conn: AsyncConnection[Any], index_id: int, document_id: int) -> State:
    await conn.execute(
        "INSERT INTO document_index_state (document_id, index_id, state)"
        " VALUES (%s, %s, 'pending') ON CONFLICT DO NOTHING",
        (document_id, index_id),
    )
    cur = await conn.execute(
        "SELECT version, state, n_chunks, queued, server_fill FROM document_index_state"
        " WHERE document_id = %s AND index_id = %s FOR UPDATE",
        (document_id, index_id),
    )
    row = await cur.fetchone()
    assert row is not None
    return State(row[0], row[1], row[2], row[3], row[4])


@dataclass(frozen=True)
class Present:
    """How many chunks of the current version exist, and how many of them have what."""

    chunks: int
    lexical: int
    vectors: int


async def chunks_present(conn: AsyncConnection[Any], index: Index, doc: Doc) -> Present:
    if index.embed_dim is None:
        cur = await conn.execute(
            "SELECT count(*), count(tsv), 0 FROM chunks"
            " WHERE index_id = %s AND document_id = %s AND doc_version = %s",
            (index.id, doc.id, doc.version),
        )
    else:
        cur = await conn.execute(
            sql.SQL(
                "SELECT count(*), count(c.tsv), count(v.chunk_row_id) FROM chunks c"
                " LEFT JOIN {} v ON v.chunk_row_id = c.id"
                " WHERE c.index_id = %s AND c.document_id = %s AND c.doc_version = %s"
            ).format(index.vector_table),
            (index.id, doc.id, doc.version),
        )
    row = await cur.fetchone()
    assert row is not None
    return Present(int(row[0]), int(row[1]), int(row[2]))


async def settle(conn: AsyncConnection[Any], index: Index, doc: Doc) -> str:
    """Recompute the state of the current version and switch the served one (9.3)."""
    st = await lock_state(conn, index.id, doc.id)
    have = await chunks_present(conn, index, doc)
    if st.n_chunks is None or have.chunks < st.n_chunks or have.lexical < have.chunks:
        new = "pending"
    elif index.embed_dim is not None and have.vectors < st.n_chunks:
        new = "lexical"
    else:
        new = "ready"
    if st.state == "failed" and new != "ready":
        new = "failed"
    served = st.version
    if served is None and new in ("lexical", "ready"):
        served = doc.version
    elif served != doc.version and new == "ready":
        await _supersede(conn, index, doc)
        served = doc.version
    await conn.execute(
        "UPDATE document_index_state SET state = %s, version = %s,"
        " queued = queued AND %s <> 'ready', updated_at = now()"
        " WHERE document_id = %s AND index_id = %s",
        (new, served, new, doc.id, index.id),
    )
    return new


async def _supersede(conn: AsyncConnection[Any], index: Index, doc: Doc) -> None:
    """Record the served version's chunks in `chunk_history` and delete them (9.3)."""
    await conn.execute(
        "INSERT INTO chunk_history (index_id, chunk_id, collection_id, doc_id, version,"
        " line_start, line_end)"
        " SELECT index_id, chunk_id, %s, %s, doc_version, line_start, line_end FROM chunks"
        " WHERE index_id = %s AND document_id = %s AND doc_version <> %s"
        " ON CONFLICT (index_id, chunk_id) DO UPDATE SET superseded_at = now()",
        (doc.collection_id, doc.doc_id, index.id, doc.id, doc.version),
    )
    await conn.execute(
        "DELETE FROM chunks WHERE index_id = %s AND document_id = %s AND doc_version <> %s",
        (index.id, doc.id, doc.version),
    )


def can_call(index: Index, embedders: Mapping[str, Embedder]) -> bool:
    """The server can embed for the index: its model, with the stored fingerprint (10.3)."""
    if index.embed_model is None:
        return False
    e = embedders.get(index.embed_model)
    return e is not None and e.available and e.fingerprint == index.fingerprint


# writes (10.2) ---------------------------------------------------------------------------


async def on_put(
    conn: AsyncConnection[Any],
    embedders: Mapping[str, Embedder],
    collection_id: int,
    document_id: int,
    new_version: bool,
    fill: str,
    *,
    retitled: bool = False,
) -> str:
    """After a document write: fill the index; returns the document's state."""
    doc = await lock_document(conn, document_id, share=False)
    assert doc is not None
    index = await get_index(conn, collection_id, "share")
    st = await lock_state(conn, index.id, doc.id)
    # chunks of a version that is neither served nor current are dropped (9.3)
    await conn.execute(
        "DELETE FROM chunks WHERE index_id = %s AND document_id = %s"
        " AND doc_version <> %s AND doc_version IS DISTINCT FROM %s",
        (index.id, doc.id, doc.version, st.version),
    )
    if new_version:
        await conn.execute(
            "UPDATE document_index_state SET state = 'pending', n_chunks = NULL,"
            " truncated = 0, attempts = 0, error = NULL, lease_until = NULL,"
            " queued = false WHERE document_id = %s AND index_id = %s",
            (doc.id, index.id),
        )
        st = await lock_state(conn, index.id, doc.id)
    else:
        await refresh_chunks(conn, index, doc, retitled=retitled)
    if not new_version and fill == "server" and st.state == "failed":
        # a re-post retries a failed document (10.3); settle recomputes the state
        await conn.execute(
            "UPDATE document_index_state SET state = 'pending', attempts = 0,"
            " error = NULL, lease_until = NULL WHERE document_id = %s AND index_id = %s",
            (doc.id, index.id),
        )
        st = await lock_state(conn, index.id, doc.id)
    if fill == "server":
        have = await chunks_present(conn, index, doc)
        if st.n_chunks is None or have.chunks < st.n_chunks:
            await chunk_document(conn, index, doc)
    state = await settle(conn, index, doc)
    if fill == "server" and state != "ready" and can_call(index, embedders):
        await _enqueue(conn, index, doc, server_fill=True)
    elif await _lexical_missing(conn, index, doc):  # a rebuild is not through yet (3.5)
        await _enqueue(conn, index, doc, server_fill=fill == "server")
    return state


async def _enqueue(
    conn: AsyncConnection[Any], index: Index, doc: Doc, *, server_fill: bool
) -> None:
    await conn.execute(
        "UPDATE document_index_state SET queued = true, server_fill = %s, lease_until = NULL"
        " WHERE document_id = %s AND index_id = %s",
        (server_fill, doc.id, index.id),
    )


async def _lexical_missing(conn: AsyncConnection[Any], index: Index, doc: Doc) -> bool:
    cur = await conn.execute(
        "SELECT EXISTS (SELECT 1 FROM chunks"
        " WHERE index_id = %s AND document_id = %s AND tsv IS NULL)",
        (index.id, doc.id),
    )
    row = await cur.fetchone()
    return bool(row and row[0])


# chunk batches from a worker (10.4) ------------------------------------------------------


@dataclass(frozen=True)
class PostedChunk:
    seq: int
    char_start: int
    char_end: int
    part: str
    heading_path: list[str]
    text: str
    vector: list[float] | None
    truncated: bool = False


async def post_batch(
    conn: AsyncConnection[Any],
    collection_id: int,
    embedders: Mapping[str, Embedder],
    document_id: int,
    version: str,
    chunker_version: str,
    fingerprint: str | None,
    n_chunks: int,
    chunks: list[PostedChunk],
) -> dict[str, Any]:
    doc = await lock_document(conn, document_id, share=True)
    assert doc is not None
    index = await get_index(conn, collection_id, "share")
    if chunker_version != index.chunker_version:
        raise IndexingError(
            409,
            "chunker_mismatch",
            "the chunker version differs from the index's",
            expected=index.chunker_version,
        )
    if fingerprint != index.fingerprint:
        raise IndexingError(
            409,
            "fingerprint_mismatch",
            "the embedding fingerprint differs from the index's",
            expected=index.fingerprint,
        )
    if doc.version != version:
        raise IndexingError(
            409, "version_mismatch", "the document has another version", version=doc.version
        )
    problems = _check_batch(index, doc, n_chunks, chunks)
    missing_vectors = index.embed_dim is not None and any(c.vector is None for c in chunks)
    if missing_vectors and not can_call(index, embedders):
        problems.append("chunks without vectors: the server cannot call this index's model")
    if problems:
        raise IndexingError(422, "invalid_batch", "the batch was rejected", problems=problems)

    st = await lock_state(conn, index.id, doc.id)
    if st.n_chunks is not None and st.n_chunks != n_chunks:
        raise IndexingError(
            409, "count_mismatch", "n_chunks differs from an earlier batch", n_chunks=st.n_chunks
        )
    if st.n_chunks is None:
        await conn.execute(
            "UPDATE document_index_state SET n_chunks = %s WHERE document_id = %s"
            " AND index_id = %s",
            (n_chunks, doc.id, index.id),
        )
    norm = await normaliser_for(conn, index)
    pos = Positions(doc.text, doc.pages)
    conflicts: list[int] = []
    for c in chunks:
        row = chunk_row(index, norm, doc, pos, _as_chunk(c))
        await conn.execute(_INSERT, row)
        stored = await _stored(conn, index, doc, c.seq)
        if (
            stored["char_start"],
            stored["char_end"],
            stored["part"],
            stored["heading_path"],
            stored["text"],
        ) != (c.char_start, c.char_end, c.part, c.heading_path, c.text):
            conflicts.append(c.seq)
            continue
        if c.vector is not None:
            await insert_vectors(conn, index, doc.id, [(stored["id"], c.vector, c.truncated)])
    if conflicts:
        raise IndexingError(
            409, "chunk_conflict", "chunks differ from the stored ones", seqs=conflicts
        )
    state = await settle(conn, index, doc)
    if missing_vectors and state != "ready":
        await _enqueue(conn, index, doc, server_fill=True)
    return {"doc_id": doc.doc_id, "version": doc.version, "state": state}


def _as_chunk(c: PostedChunk) -> Chunk:
    part: Literal["text", "table"] = "table" if c.part == "table" else "text"
    return Chunk(c.seq, c.char_start, c.char_end, part, tuple(c.heading_path), c.text)


def _check_batch(index: Index, doc: Doc, n_chunks: int, chunks: list[PostedChunk]) -> list[str]:
    problems: list[str] = []
    seen: set[int] = set()
    for c in chunks:
        where = f"chunks[seq={c.seq}]"
        if not 0 <= c.seq < n_chunks:
            problems.append(f"{where}: seq must be below n_chunks")
        if c.seq in seen:
            problems.append(f"{where}: seq appears twice")
        seen.add(c.seq)
        if not 0 <= c.char_start <= c.char_end <= len(doc.text):
            problems.append(f"{where}: offsets must lie within the document")
        if c.part not in ("text", "table"):
            problems.append(f"{where}: part must be text or table")
        if c.truncated and c.vector is None:
            problems.append(f"{where}: truncated is said of a vector, and there is none")
        if c.vector is not None:
            if index.embed_dim is None:
                problems.append(f"{where}: a lexical-only index takes no vectors")
            elif len(c.vector) != index.embed_dim:
                problems.append(f"{where}: the vector must have {index.embed_dim} dimensions")
    return problems


async def _stored(conn: AsyncConnection[Any], index: Index, doc: Doc, seq: int) -> dict[str, Any]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, char_start, char_end, part, heading_path, text FROM chunks"
            " WHERE index_id = %s AND document_id = %s AND doc_version = %s AND seq = %s",
            (index.id, doc.id, doc.version, seq),
        )
        row = await cur.fetchone()
    assert row is not None
    row["heading_path"] = list(row["heading_path"])
    return dict(row)
