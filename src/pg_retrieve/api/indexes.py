"""The index of a collection and chunk batches (docs/spec.md 3, 10.3, 10.4, 11.2).

Registered before the collection routes: `{name:path}` would otherwise swallow
`<collection>/index`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from psycopg import AsyncConnection
from pydantic import Field, model_validator

from pg_retrieve.api.deps import CallerDep, ConnDep, ServiceDep
from pg_retrieve.api.errors import ApiError, not_found
from pg_retrieve.api.routes import require
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Role
from pg_retrieve.config import SERVICE_SETTINGS
from pg_retrieve.documents import store as doc_store
from pg_retrieve.documents.store import DocumentError
from pg_retrieve.embedding import paused_s
from pg_retrieve.embedding.errors import EmbeddingError
from pg_retrieve.indexes import fill, rebuild, stats
from pg_retrieve.indexes import store as index_store
from pg_retrieve.indexes.store import IndexingError
from pg_retrieve.plain import Body

router = APIRouter()
# Registered before the document routes, whose `{name:path}/documents` would match it.
early = APIRouter()


def _error(exc: IndexingError) -> ApiError:
    return ApiError(exc.status, exc.error, exc.message, exc.detail)


# the index (3.3, 3.5) ---------------------------------------------------------------------


@router.get("/collections/{name:path}/index")
async def get_index(name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.READ, "index.get")
    found = await _index(conn, coll.id)
    embedder = svc.embedders.get(found.embed_model) if found.embed_model else None
    return {
        **found.out(),
        "outdated": await index_store.outdated_now(conn, found, svc.config),
        **await index_store.counts(conn, found.id),
        "lex_stats": _stats_out(await stats.get(conn, found.id)),
        "embedding_paused_s": round(paused_s(embedder), 1) if embedder else 0.0,
    }


async def _index(conn: AsyncConnection[Any], collection_id: int) -> index_store.Index:
    try:
        return await index_store.get(conn, collection_id)
    except IndexingError as exc:
        raise _error(exc) from exc


class RebuildRequest(Body):
    chunker: str | None = None
    chunker_options: dict[str, Any] | None = None
    vectors: bool | None = None
    fill: Literal["server", "none"] = "server"

    @model_validator(mode="before")
    @classmethod
    def _moved(cls, data: Any) -> Any:
        moved = [n for n in SERVICE_SETTINGS if isinstance(data, dict) and n in data]
        if moved:
            raise ValueError(
                "set for the whole service by the configuration, not per collection: "
                + ", ".join(f"{n} (index.{n})" for n in moved)
            )
        return data


@router.post("/collections/{name:path}/index:rebuild")
async def rebuild_index(
    name: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    body: RebuildRequest | None = None,
) -> dict[str, Any]:
    """Change the settings and recompute what depends on them (3.5)."""
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "index.rebuild")
    body = body or RebuildRequest()
    # omitted fields keep their value, and so does null
    given = body.model_dump(include=set(index_store.FIELDS), exclude_none=True)
    try:
        done = await rebuild.rebuild(
            conn, svc.config, coll.id, given, server_fill=body.fill == "server"
        )
    except IndexingError as exc:
        raise _error(exc) from exc
    if done.changed:
        await auth_store.audit(
            conn,
            who.principal_id,
            "index.rebuild",
            "ok",
            collection=name,
            detail={"settings": sorted(given), "removed": done.removed, "fill": body.fill},
        )
    return {
        "changed": done.changed,
        "removed": done.removed,
        "affected_documents": done.affected,
        **done.index.out(),
        **await index_store.counts(conn, done.index.id),
    }


@router.post("/collections/{name:path}/index:retry")
async def retry_failed(name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.retry")
    found = await _index(conn, coll.id)
    cur = await conn.execute(
        "UPDATE document_index_state SET queued = true, attempts = 0, lease_until = NULL"
        " WHERE index_id = %s AND state = 'failed'",
        (found.id,),
    )
    return {"queued": cur.rowcount}


class EmbedRequest(Body):
    inputs: list[str] = Field(min_length=1)


@router.post("/collections/{name:path}/index:embed")
async def embed_inputs(
    name: str,
    body: EmbedRequest,
    who: CallerDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    """The inputs embedded through the service's endpoint, as given (14.3)."""
    async with svc.pool.connection() as conn:  # returned before the model call (1.5)
        coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.embed")
        found = await _index(conn, coll.id)
    if found.embed_model is None:
        raise ApiError(422, "invalid", "the index is lexical-only")
    limits = svc.config.embed
    problems = []
    if len(body.inputs) > limits.check_max_texts:
        problems.append(f"inputs: at most {limits.check_max_texts}")
    problems += [
        f"inputs[{i}]: at most {limits.check_max_chars} characters"
        for i, text in enumerate(body.inputs)
        if len(text) > limits.check_max_chars
    ]
    if problems:
        raise ApiError(422, "invalid", "the request was rejected", {"problems": problems})
    if not fill.can_call(found, svc.embedders):
        raise ApiError(409, "not_callable", "the service cannot call this index's model")
    embedder = svc.embedders[found.embed_model]
    try:
        vectors = await embedder.embed(body.inputs)
    except EmbeddingError as exc:
        raise ApiError(502, "model_error", str(exc)) from exc
    return {"model": found.embed_model, "fingerprint": found.fingerprint, "vectors": vectors}


@early.get("/collections/{name:path}/index/documents")
async def index_documents(
    name: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    state: str = "pending,lexical,ready,failed",
    limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Documents of the index by state, for a worker (10.4)."""
    coll, _ = await require(svc, conn, who, name, Role.READ, "index.documents")
    wanted = tuple(s for s in state.split(",") if s)
    bad = [s for s in wanted if s not in index_store.STATES]
    if bad or not wanted:
        raise ApiError(
            422, "invalid", f"state: a comma-separated list of {', '.join(index_store.STATES)}"
        )
    try:
        after = doc_store.decode_cursor(cursor) if cursor else None
    except DocumentError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    found = await _index(conn, coll.id)
    rows, last = await index_store.document_states(conn, found.id, wanted, limit, after)
    return {"documents": rows, "next": doc_store.encode_cursor(last) if last else None}


def _stats_out(st: stats.Stats | None) -> dict[str, Any] | None:
    if st is None:
        return None
    return {
        "n_chunks": st.n_chunks,
        "avg_len": st.avg_len,
        "refreshed_at": st.refreshed_at.isoformat(),
    }


@router.post("/collections/{name:path}/index:refresh-stats")
async def refresh_stats(
    name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    """Refresh the BM25 statistics now (6.5)."""
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.refresh_stats")
    found = await _index(conn, coll.id)
    if found.lexical_backend != "tsvector":
        raise ApiError(409, "no_statistics", "the index does not use tsvector storage")
    if not await stats.refresh(conn, found.id, svc.config.lexical.bm25.refresh_timeout_s):
        raise ApiError(409, "busy", "the statistics of this index are being refreshed")
    return {"lex_stats": _stats_out(await stats.get(conn, found.id))}


# chunk batches (10.4) ---------------------------------------------------------------------


class ChunkIn(Body):
    seq: int = Field(ge=0)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    part: Literal["text", "table"] = "text"
    heading_path: list[str] = Field(default_factory=list)
    text: str
    vector: list[float] | None = None
    truncated: bool = False  # the vector is of a shortened input (12.8)


class BatchRequest(Body):
    doc_id: str = Field(pattern=r"^[A-Za-z0-9._:-]+$", max_length=300)
    version: str = Field(pattern=r"^[0-9a-f]{64}$")
    chunker_version: str
    embed_fingerprint: str | None
    n_chunks: int = Field(ge=0)
    chunks: list[ChunkIn] = Field(max_length=10_000)


@router.post("/collections/{name:path}/index/chunks")
async def post_chunks(
    name: str,
    body: BatchRequest,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.chunks")
    cur = await conn.execute(
        "SELECT id FROM documents WHERE collection_id = %s AND doc_id = %s",
        (coll.id, body.doc_id),
    )
    row = await cur.fetchone()
    if row is None:
        raise not_found("document")
    chunks = [
        fill.PostedChunk(
            c.seq, c.char_start, c.char_end, c.part, c.heading_path, c.text, c.vector, c.truncated
        )
        for c in body.chunks
    ]
    try:
        result = await fill.post_batch(
            conn,
            coll.id,
            svc.embedders,
            int(row[0]),
            body.version,
            body.chunker_version,
            body.embed_fingerprint,
            body.n_chunks,
            chunks,
        )
    except IndexingError as exc:
        raise _error(exc) from exc
    return {"collection": name, **result}
