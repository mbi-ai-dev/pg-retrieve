"""Indexes of a collection: creation, listing, status, default and deletion (docs/spec.md 3).

An index stores its settings resolved once, at creation (3.5): later configuration
changes never alter it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import AsyncConnection, errors, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pg_retrieve import chunking, normalising, registry
from pg_retrieve.config import Config
from pg_retrieve.embedding.inputs import TITLE
from pg_retrieve.normalising import Normaliser, NormaliserError

HNSW_MAX_DIM = {"vector": 2000, "halfvec": 4000}
"""pgvector's limit on the dimensions an HNSW index takes, per column type (3.6)."""

CONTEXT_TOKENS = 32
"""Tokens set aside for the context line of 12.8 in the model-limit check."""

FIELDS = ("chunker", "chunker_options", "embedding", "normaliser", "lexicon", "lexical_backend")


class IndexingError(Exception):
    """A request the index rules reject; `status` is the HTTP status to answer with."""

    def __init__(self, status: int, error: str, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.status = status
        self.error = error
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class Index:
    id: int
    collection_id: int
    name: str
    chunker: str
    chunker_version: str
    chunker_options: dict[str, Any]
    embed_model: str | None
    embed: dict[str, Any] | None  # {"fingerprint": ..., "model": {the model entry}}
    embed_dim: int | None
    normaliser: str
    normaliser_version: str
    lexicon_id: int | None
    lexicon: str | None  # name@version
    lexical_backend: str
    status: str
    created_at: datetime
    is_default: bool

    @property
    def fingerprint(self) -> str | None:
        return None if self.embed is None else str(self.embed["fingerprint"])

    @property
    def model_entry(self) -> dict[str, Any] | None:
        """The stored model entry without the service's own `backend` and `endpoint`,
        as a worker needs it (10.4)."""
        if self.embed is None:
            return None
        hidden = ("backend", "endpoint")
        return {k: v for k, v in self.embed["model"].items() if k not in hidden}

    @property
    def vector_table(self) -> sql.Identifier:
        return vector_table(self.id)

    def out(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "default": self.is_default,
            "chunker": self.chunker,
            "chunker_version": self.chunker_version,
            "chunker_options": self.chunker_options,
            "embedding": None
            if self.embed_model is None
            else {
                "model": self.embed_model,
                "fingerprint": self.fingerprint,
                "dimension": self.embed_dim,
                "entry": self.model_entry,
            },
            "normaliser": self.normaliser,
            "normaliser_version": self.normaliser_version,
            "lexicon": self.lexicon,
            "lexical_backend": self.lexical_backend,
            "created_at": self.created_at,
        }


def vector_table(index_id: int) -> sql.Identifier:
    return sql.Identifier(f"chunk_vectors_{index_id}")


_SELECT = (
    "SELECT i.id, i.collection_id, i.name, i.chunker, i.chunker_version, i.chunker_options,"
    " i.embed_model, i.embed_fingerprint, i.embed_dim, i.normaliser, i.normaliser_version,"
    " i.lexicon_id, l.name || '@' || l.version, i.lexical_backend, i.status, i.created_at,"
    " c.default_index_id IS NOT DISTINCT FROM i.id"
    " FROM indexes i JOIN collections c ON c.id = i.collection_id"
    " LEFT JOIN lexicons l ON l.id = i.lexicon_id"
)


def _index(row: Any) -> Index:
    return Index(
        int(row[0]),
        int(row[1]),
        row[2],
        row[3],
        row[4],
        dict(row[5]),
        row[6],
        dict(row[7]) if row[7] is not None else None,
        row[8],
        row[9],
        row[10],
        row[11],
        row[12],
        row[13],
        row[14],
        row[15],
        bool(row[16]),
    )


async def listing(conn: AsyncConnection[Any], collection_id: int) -> list[Index]:
    cur = await conn.execute(
        _SELECT + " WHERE i.collection_id = %s ORDER BY i.name", (collection_id,)
    )
    return [_index(r) for r in await cur.fetchall()]


async def get(conn: AsyncConnection[Any], collection_id: int, name: str) -> Index:
    cur = await conn.execute(
        _SELECT + " WHERE i.collection_id = %s AND i.name = %s", (collection_id, name)
    )
    row = await cur.fetchone()
    if row is None:
        raise IndexingError(404, "not_found", "index not found")
    return _index(row)


async def by_id(conn: AsyncConnection[Any], index_id: int) -> Index | None:
    cur = await conn.execute(_SELECT + " WHERE i.id = %s", (index_id,))
    row = await cur.fetchone()
    return _index(row) if row else None


# creation (3.5) -----------------------------------------------------------------------


@dataclass(frozen=True)
class Resolved:
    chunker: str
    chunker_options: dict[str, Any]
    chunker_version: str
    embed_model: str | None
    embed: dict[str, Any] | None
    embed_dim: int | None
    normaliser: str
    normaliser_version: str
    lexicon_id: int | None
    lexical_backend: str


async def resolve(
    conn: AsyncConnection[Any], config: Config, collection_id: int, given: dict[str, Any]
) -> Resolved:
    """The settings of a new index: the request over `index.defaults`, checked (3.5)."""
    d = config.index.defaults
    s: dict[str, Any] = {
        "chunker": d.chunker,
        "chunker_options": d.chunker_options,
        "embedding": d.embedding,
        "normaliser": d.normaliser,
        "lexicon": d.lexicon,
        "lexical_backend": d.lexical_backend,
        **given,
    }
    problems: list[str] = []
    options: dict[str, Any] = {}
    version = ""
    try:
        chunking.get(s["chunker"])
        options = chunking.effective_options(s["chunker"], s["chunker_options"] or {})
        version = chunking.chunker_version(s["chunker"], options)
    except chunking.ChunkerError as exc:
        problems.append(f"chunker: {exc}")

    embed: dict[str, Any] | None = None
    dim: int | None = None
    if s["embedding"] is not None:
        model = config.models.embedding.get(s["embedding"])
        if model is None:
            problems.append(f"embedding: unknown model {s['embedding']!r}")
        else:
            dim = model.dimension
            entry = model.model_dump(mode="json")
            embed = {"fingerprint": model.fingerprint, "model": entry}
            vtype = config.index.vector_type
            if dim > HNSW_MAX_DIM[vtype]:
                problems.append(
                    f"embedding: {dim} dimensions exceed the HNSW limit of"
                    f" {HNSW_MAX_DIM[vtype]} for {vtype}"
                )
            need = _input_tokens(config, options, model.document_prefix)
            if need is not None and need > model.max_input_tokens:
                problems.append(
                    f"embedding: chunks of up to {options['max_chars']} characters need"
                    f" about {need} tokens, over the model's {model.max_input_tokens}"
                )

    lexicon_id: int | None = None
    normaliser_version = ""
    lexicon_body: dict[str, Any] | None = None
    lexicon_ok = True
    if s["lexicon"] is not None:
        try:
            entry_l = await registry.resolve(conn, "lexicons", collection_id, s["lexicon"])
            lexicon_id, lexicon_body = entry_l.id, entry_l.body
        except registry.RegistryError as exc:
            problems.append(f"lexicon: {exc.message}")
            lexicon_ok = False
    if lexicon_ok:  # otherwise the lexicon problem is the one to report
        try:
            normaliser_version = normalising.build(s["normaliser"], lexicon_body).version
        except NormaliserError as exc:
            problems.append(f"normaliser: {exc}")

    backend = s["lexical_backend"]
    if backend == "auto":
        backend = "tsvector"  # pg_textsearch is not built yet (6.2)
    elif backend != "tsvector":
        problems.append(f"lexical_backend: {backend} is not available (built: tsvector)")

    if problems:
        raise IndexingError(422, "invalid_index", "the index was rejected", problems=problems)
    return Resolved(
        s["chunker"],
        options,
        version,
        s["embedding"],
        embed,
        dim,
        s["normaliser"],
        normaliser_version,
        lexicon_id,
        backend,
    )


def _input_tokens(config: Config, options: dict[str, Any], prefix: str) -> int | None:
    """Tokens the longest chunk may need, at the lowest characters per token (12.8)."""
    max_chars = options.get("max_chars")
    if not isinstance(max_chars, int):
        return None
    ratio = config.index.chars_per_token_min
    title = TITLE in prefix  # the title is filled in where the context line had it
    context = CONTEXT_TOKENS if options.get("context_header", False) or title else 0
    return math.ceil((max_chars + len(prefix.replace(TITLE, ""))) / ratio) + context


async def create(
    conn: AsyncConnection[Any],
    config: Config,
    collection_id: int,
    name: str,
    given: dict[str, Any],
    *,
    status: str = "building",
    fill: str = "server",
) -> Index:
    """Create the index, its vector table, and a state row per document (3.5, 9.2)."""
    r = await resolve(conn, config, collection_id, given)
    try:
        async with conn.transaction():
            cur = await conn.execute(
                "INSERT INTO indexes (collection_id, name, chunker, chunker_version,"
                " chunker_options, embed_model, embed_fingerprint, embed_dim, normaliser,"
                " normaliser_version, lexicon_id, lexical_backend, status)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
                (
                    collection_id,
                    name,
                    r.chunker,
                    r.chunker_version,
                    Jsonb(r.chunker_options),
                    r.embed_model,
                    Jsonb(r.embed) if r.embed is not None else None,
                    r.embed_dim,
                    r.normaliser,
                    r.normaliser_version,
                    r.lexicon_id,
                    r.lexical_backend,
                    status,
                ),
            )
    except errors.UniqueViolation as exc:
        raise IndexingError(409, "exists", f"index {name} exists") from exc
    except errors.CheckViolation as exc:
        raise IndexingError(422, "invalid_index", f"invalid index name {name!r}") from exc
    row = await cur.fetchone()
    assert row is not None
    index_id = int(row[0])
    if r.embed_dim is not None:
        await _create_vector_table(conn, index_id, r.embed_dim, config.index.vector_type)
    await conn.execute(
        "INSERT INTO document_index_state (document_id, index_id, state, queued)"
        " SELECT id, %s, 'pending', %s FROM documents WHERE collection_id = %s",
        (index_id, fill == "server", collection_id),
    )
    created = await by_id(conn, index_id)
    assert created is not None
    return created


async def _create_vector_table(
    conn: AsyncConnection[Any], index_id: int, dim: int, vtype: str
) -> None:
    table = vector_table(index_id)
    ops = sql.SQL("halfvec_cosine_ops" if vtype == "halfvec" else "vector_cosine_ops")
    await conn.execute(
        sql.SQL(
            "CREATE TABLE {} (chunk_row_id bigint PRIMARY KEY REFERENCES chunks ON DELETE CASCADE,"
            " embedding {}({}) NOT NULL)"
        ).format(table, sql.SQL(vtype), sql.Literal(dim))
    )
    await conn.execute(
        sql.SQL("CREATE INDEX {} ON {} USING hnsw (embedding {})").format(
            sql.Identifier(f"chunk_vectors_{index_id}_hnsw"), table, ops
        )
    )


async def create_default(conn: AsyncConnection[Any], config: Config, collection_id: int) -> Index:
    """The `default` index of a new collection, `ready` from the start (3.3)."""
    index = await create(conn, config, collection_id, "default", {}, status="ready")
    await conn.execute(
        "UPDATE collections SET default_index_id = %s WHERE id = %s", (index.id, collection_id)
    )
    return await get(conn, collection_id, "default")


# status, default and deletion -----------------------------------------------------------

_TRANSITIONS = {("building", "ready"), ("ready", "retired"), ("retired", "ready")}


async def set_status(
    conn: AsyncConnection[Any], collection_id: int, name: str, status: str
) -> Index:
    index = await get(conn, collection_id, name)
    if index.status == status:
        return index
    if (index.status, status) not in _TRANSITIONS:
        raise IndexingError(
            409, "invalid_transition", f"an index cannot go from {index.status} to {status}"
        )
    if index.is_default and status != "ready":
        raise IndexingError(409, "is_default", "the default index cannot be retired")
    await conn.execute("UPDATE indexes SET status = %s WHERE id = %s", (status, index.id))
    return await get(conn, collection_id, name)


async def set_default(conn: AsyncConnection[Any], collection_id: int, name: str) -> Index:
    index = await get(conn, collection_id, name)
    if index.status != "ready":
        raise IndexingError(409, "not_ready", f"index {name} is {index.status}, not ready")
    await conn.execute(
        "UPDATE collections SET default_index_id = %s WHERE id = %s", (index.id, collection_id)
    )
    return await get(conn, collection_id, name)


async def delete(conn: AsyncConnection[Any], collection_id: int, name: str) -> Index:
    index = await get(conn, collection_id, name)
    if index.is_default:
        raise IndexingError(409, "is_default", "the default index cannot be deleted")
    await drop(conn, index.id, index.embed_dim is not None)
    return index


async def drop(conn: AsyncConnection[Any], index_id: int, has_vectors: bool) -> None:
    """Remove the vector table first; chunks, state and statistics go by cascade."""
    if has_vectors:
        await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(vector_table(index_id)))
    await conn.execute("DELETE FROM indexes WHERE id = %s", (index_id,))


async def drop_vector_tables(conn: AsyncConnection[Any], collection_id: int) -> None:
    """Before a collection is deleted: its indexes' vector tables are not cascaded."""
    cur = await conn.execute(
        "SELECT id FROM indexes WHERE collection_id = %s AND embed_dim IS NOT NULL",
        (collection_id,),
    )
    for (index_id,) in await cur.fetchall():
        await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(vector_table(int(index_id))))


async def counts(conn: AsyncConnection[Any], index_id: int) -> dict[str, Any]:
    """Documents per state, queue length and truncated chunks (3.5, 10.3)."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT state, count(*) AS n, count(*) FILTER (WHERE queued) AS queued,"
            " sum(truncated) AS truncated"
            " FROM document_index_state WHERE index_id = %s GROUP BY state",
            (index_id,),
        )
        rows = list(await cur.fetchall())
    states = {s: 0 for s in STATES}
    for r in rows:
        states[r["state"]] = int(r["n"])
    return {
        "documents": sum(states.values()),
        "states": states,
        "queued": sum(int(r["queued"]) for r in rows),
        "truncated_chunks": sum(int(r["truncated"] or 0) for r in rows),
    }


STATES = ("pending", "lexical", "ready", "failed")


async def document_states(
    conn: AsyncConnection[Any],
    index_id: int,
    states: tuple[str, ...],
    limit: int,
    after: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """Documents of the index in `states`, in `doc_id` order after `after` (10.4); the
    cursor is the last `doc_id` of a page, encoded by the caller."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT d.doc_id, d.version, s.state, s.queued, s.n_chunks"
            " FROM document_index_state s JOIN documents d ON d.id = s.document_id"
            " WHERE s.index_id = %s AND s.state = ANY(%s)"
            " AND (%s::text IS NULL OR d.doc_id > %s)"
            " ORDER BY d.doc_id LIMIT %s",
            (index_id, list(states), after, after, limit + 1),
        )
        rows = list(await cur.fetchall())
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (rows[-1]["doc_id"] if more else None)


async def normaliser_for(conn: AsyncConnection[Any], index: Index) -> Normaliser:
    """The normaliser the index pins; a version mismatch is an error (2.2)."""
    body = None
    if index.lexicon_id is not None:
        entry = await registry.by_id(conn, "lexicons", index.lexicon_id)
        body = entry.body if entry else None
    norm = normalising.build(index.normaliser, body)
    if norm.version != index.normaliser_version:
        raise NormaliserError(
            f"index {index.name} pins {index.normaliser} {index.normaliser_version},"
            f" the service has {norm.version}"
        )
    return norm
