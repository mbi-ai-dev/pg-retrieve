"""The index of a collection: its settings, creation and reporting (docs/spec.md 3).

A collection chooses its chunker and whether it has vectors; the model, normaliser, lexicon
and lexical backend are the service's (3.1). An index stores all of them resolved, at
creation or by a rebuild (3.3, `rebuild.py`): later configuration changes never alter it,
they make it outdated.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from psycopg import AsyncConnection, sql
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

FIELDS = ("chunker", "chunker_options", "vectors")
"""What a collection chooses; the other settings are the service's."""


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
    created_at: datetime
    revision: int  # counts rebuilds: work begun under another one is discarded (3.5)
    own_lexicon: bool = False  # of the collection, from a version that had such lexicons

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

    def summary(self) -> dict[str, Any]:
        """The settings without options and model entry, for `list_collections` (4.9)."""
        return {
            "chunker": self.chunker,
            "embedding": self.embed_model,
            "normaliser": self.normaliser,
            "lexicon": self.lexicon,
            "lexical_backend": self.lexical_backend,
            **self.versions(),
        }

    def versions(self) -> dict[str, Any]:
        """What an evaluation run records of the index that answered (3.3)."""
        return {
            "chunker_version": self.chunker_version,
            "fingerprint": self.fingerprint,
            "normaliser_version": self.normaliser_version,
        }


def vector_table(index_id: int) -> sql.Identifier:
    return sql.Identifier(f"chunk_vectors_{index_id}")


_SELECT = (
    "SELECT i.id, i.collection_id, i.chunker, i.chunker_version, i.chunker_options,"
    " i.embed_model, i.embed_fingerprint, i.embed_dim, i.normaliser, i.normaliser_version,"
    " i.lexicon_id, l.name || '@' || l.version, i.lexical_backend, i.created_at, i.revision,"
    " l.collection_id IS NOT NULL"
    " FROM indexes i LEFT JOIN lexicons l ON l.id = i.lexicon_id"
)


def _index(row: Any) -> Index:
    return Index(
        id=int(row[0]),
        collection_id=int(row[1]),
        chunker=row[2],
        chunker_version=row[3],
        chunker_options=dict(row[4]),
        embed_model=row[5],
        embed=dict(row[6]) if row[6] is not None else None,
        embed_dim=row[7],
        normaliser=row[8],
        normaliser_version=row[9],
        lexicon_id=row[10],
        lexicon=row[11],
        lexical_backend=row[12],
        created_at=row[13],
        revision=int(row[14]),
        own_lexicon=bool(row[15]),
    )


Lock = Literal["share", "rebuild"]
"""`share` keeps the settings as read until the transaction ends; `rebuild` also waits
for every holder of `share`. Taken after the document's lock, before its state's."""
_LOCKS: dict[Lock | None, str] = {
    None: "",
    "share": " FOR SHARE OF i",
    "rebuild": " FOR NO KEY UPDATE OF i",
}


async def get(conn: AsyncConnection[Any], collection_id: int, lock: Lock | None = None) -> Index:
    """The index of a collection."""
    cur = await conn.execute(
        _SELECT + " WHERE i.collection_id = %s" + _LOCKS[lock], (collection_id,)
    )
    row = await cur.fetchone()
    if row is None:  # created with the collection: only while that is being deleted
        raise IndexingError(404, "not_found", "the collection has no index")
    return _index(row)


async def of_collections(
    conn: AsyncConnection[Any], collection_ids: Sequence[int]
) -> dict[int, Index]:
    """The indexes of several collections, by collection id."""
    cur = await conn.execute(_SELECT + " WHERE i.collection_id = ANY(%s)", (list(collection_ids),))
    return {index.collection_id: index for index in map(_index, await cur.fetchall())}


async def by_id(
    conn: AsyncConnection[Any], index_id: int, lock: Lock | None = None
) -> Index | None:
    cur = await conn.execute(_SELECT + " WHERE i.id = %s" + _LOCKS[lock], (index_id,))
    row = await cur.fetchone()
    return _index(row) if row else None


# creation (3.3) -----------------------------------------------------------------------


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


async def resolve(conn: AsyncConnection[Any], config: Config, s: dict[str, Any]) -> Resolved:
    """A collection's settings `s` (every name of `FIELDS`) with the service's, checked
    and resolved (3.3)."""
    service = config.index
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
    name = service.embedding if s["vectors"] else None
    if s["vectors"] and name is None:
        problems.append("vectors: the service has no embedding model (index.embedding)")
    if name is not None:
        model = config.models.embedding.get(name)
        if model is None:
            problems.append(f"index.embedding: unknown model {name!r}")
        else:
            dim = model.dimension
            entry = model.model_dump(mode="json")
            embed = {"fingerprint": model.fingerprint, "model": entry}
            vtype = config.index.vector_type
            if dim > HNSW_MAX_DIM[vtype]:
                problems.append(
                    f"index.embedding: {dim} dimensions exceed the HNSW limit of"
                    f" {HNSW_MAX_DIM[vtype]} for {vtype}"
                )
            need = _input_tokens(config, options, model.document_prefix)
            if need is not None and need > model.max_input_tokens:
                problems.append(
                    f"index.embedding: chunks of up to {options['max_chars']} characters need"
                    f" about {need} tokens, over the model's {model.max_input_tokens}"
                )

    normaliser_version = ""
    lexicon_id: int | None = None
    lexicon_body: dict[str, Any] | None = None
    lexicon_ok = True
    if service.lexicon is not None:
        try:
            entry_l = await registry.resolve(conn, "lexicons", None, service.lexicon)
            lexicon_id, lexicon_body = entry_l.id, entry_l.body
        except registry.RegistryError as exc:
            problems.append(f"index.lexicon: {exc.message}")
            lexicon_ok = False
    if lexicon_ok:  # otherwise the lexicon problem is the one to report
        try:
            normaliser_version = normalising.build(service.normaliser, lexicon_body).version
        except NormaliserError as exc:
            problems.append(f"index.normaliser: {exc}")

    backend = lexical_backend(config)
    if backend != "tsvector":
        problems.append(f"index.lexical_backend: {backend} is not available (built: tsvector)")

    if problems:
        raise IndexingError(422, "invalid_index", "the index was rejected", problems=problems)
    return Resolved(
        s["chunker"],
        options,
        version,
        name,
        embed,
        dim,
        service.normaliser,
        normaliser_version,
        lexicon_id,
        backend,
    )


def lexical_backend(config: Config) -> str:
    """The service's backend; `auto` is tsvector, as pg_textsearch is not built yet (6.2)."""
    backend = config.index.lexical_backend
    return "tsvector" if backend == "auto" else backend


def _new(config: Config) -> dict[str, Any]:
    d = config.index.defaults
    return {
        "chunker": d.chunker,
        "chunker_options": d.chunker_options,
        "vectors": config.index.embedding is not None,
    }


async def check_settings(conn: AsyncConnection[Any], config: Config) -> None:
    """Raises `IndexingError` when no collection could be created with the configuration."""
    await resolve(conn, config, _new(config))


def outdated(index: Index, config: Config) -> list[str]:
    """The service settings the index was not built with (3.3). A collection without
    vectors chose so and is not outdated for it."""
    service = config.index
    out = []
    if index.embed_model is not None:
        model = config.models.embedding.get(service.embedding) if service.embedding else None
        if model is None or model.fingerprint != index.fingerprint:
            out.append("embedding")
    if index.normaliser != service.normaliser:
        out.append("normaliser")
    if index.lexicon != service.lexicon or index.own_lexicon:
        out.append("lexicon")
    if index.lexical_backend != lexical_backend(config):
        out.append("lexical_backend")
    return out


async def outdated_now(conn: AsyncConnection[Any], index: Index, config: Config) -> list[str]:
    """`outdated`, and whether the normaliser's code is another since the index was built."""
    out = outdated(index, config)
    if "normaliser" not in out:
        try:
            await normaliser_for(conn, index)
        except NormaliserError:
            out.append("normaliser")
    return out


async def all_outdated(conn: AsyncConnection[Any], config: Config) -> dict[str, list[str]]:
    """The collections with an outdated index and the settings that differ."""
    cur = await conn.execute("SELECT id, name FROM collections ORDER BY name")
    names = {int(i): str(n) for i, n in await cur.fetchall()}
    found = await of_collections(conn, list(names))
    checked = {
        name: await outdated_now(conn, found[i], config) for i, name in names.items() if i in found
    }
    return {name: fields for name, fields in checked.items() if fields}


def _input_tokens(config: Config, options: dict[str, Any], prefix: str) -> int | None:
    """Tokens the longest chunk may need, at the lowest characters per token (12.8)."""
    max_chars = options.get("max_chars")
    if not isinstance(max_chars, int):
        return None
    ratio = config.index.chars_per_token_min
    title = TITLE in prefix  # the title is filled in where the context line had it
    context = CONTEXT_TOKENS if options.get("context_header", False) or title else 0
    return math.ceil((max_chars + len(prefix.replace(TITLE, ""))) / ratio) + context


async def create(conn: AsyncConnection[Any], config: Config, collection_id: int) -> Index:
    """The index of a new collection, from the configuration, with its vector table."""
    r = await resolve(conn, config, _new(config))
    cur = await conn.execute(
        "INSERT INTO indexes (collection_id, chunker, chunker_version, chunker_options,"
        " embed_model, embed_fingerprint, embed_dim, normaliser, normaliser_version,"
        " lexicon_id, lexical_backend)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (collection_id, *columns(r)),
    )
    row = await cur.fetchone()
    assert row is not None
    if r.embed_dim is not None:
        await create_vector_table(conn, int(row[0]), r.embed_dim, config.index.vector_type)
    return await get(conn, collection_id)


def columns(r: Resolved) -> tuple[Any, ...]:
    """The values of the settings' columns, in the order of `create` and the rebuild."""
    return (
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
    )


async def create_vector_table(
    conn: AsyncConnection[Any], index_id: int, dim: int, vtype: str
) -> None:
    table = vector_table(index_id)
    await conn.execute(
        sql.SQL(
            "CREATE TABLE {} (chunk_row_id bigint PRIMARY KEY REFERENCES chunks ON DELETE CASCADE,"
            " embedding {}({}) NOT NULL)"
        ).format(table, sql.SQL(vtype), sql.Literal(dim))
    )
    await _create_hnsw(conn, index_id, vtype)


async def reset_vector_table(
    conn: AsyncConnection[Any], index_id: int, dim: int, vtype: str
) -> None:
    """Empty the vector table and give it another column type. Dropping it would lock
    `chunks`, and with it every search of the service, for its foreign key (3.5)."""
    table = vector_table(index_id)
    await conn.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(_hnsw(index_id)))
    await conn.execute(sql.SQL("TRUNCATE {}").format(table))
    await conn.execute(
        sql.SQL("ALTER TABLE {} ALTER COLUMN embedding TYPE {}({})").format(
            table, sql.SQL(vtype), sql.Literal(dim)
        )
    )
    await _create_hnsw(conn, index_id, vtype)


def _hnsw(index_id: int) -> sql.Identifier:
    return sql.Identifier(f"chunk_vectors_{index_id}_hnsw")


async def _create_hnsw(conn: AsyncConnection[Any], index_id: int, vtype: str) -> None:
    ops = sql.SQL("halfvec_cosine_ops" if vtype == "halfvec" else "vector_cosine_ops")
    await conn.execute(
        sql.SQL("CREATE INDEX {} ON {} USING hnsw (embedding {})").format(
            _hnsw(index_id), vector_table(index_id), ops
        )
    )


async def drop_vector_table(conn: AsyncConnection[Any], index_id: int) -> None:
    await conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(vector_table(index_id)))


async def delete_collection(conn: AsyncConnection[Any], collection_id: int) -> None:
    """Delete a collection the caller has locked (`documents.store.lock_collection`), with
    everything in it. Taking the locks in the order of 10.2 waits for work in progress."""
    await conn.execute(
        "SELECT 1 FROM documents WHERE collection_id = %s ORDER BY id FOR UPDATE",
        (collection_id,),
    )
    index = await get(conn, collection_id, "rebuild")
    await conn.execute("DELETE FROM collections WHERE id = %s", (collection_id,))
    # not part of the cascade, and last: it locks `chunks` until the commit (3.5)
    await drop_vector_table(conn, index.id)


async def counts(conn: AsyncConnection[Any], index_id: int) -> dict[str, Any]:
    """Documents per state, queue length and truncated chunks (3.3, 10.3)."""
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
            f"the index pins {index.normaliser} {index.normaliser_version},"
            f" the service has {norm.version}"
        )
    return norm
