"""Index endpoints and chunk batches (docs/spec.md 3.5, 10.3, 10.4, 11.2).

Registered before the collection routes: `{name:path}` would otherwise swallow
`<collection>/indexes/<index>`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from pg_retrieve.api.deps import CallerDep, ConnDep, ServiceDep
from pg_retrieve.api.errors import ApiError, not_found
from pg_retrieve.api.routes import require
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Role
from pg_retrieve.documents import store as doc_store
from pg_retrieve.documents.store import DocumentError
from pg_retrieve.embedding.errors import EmbeddingError
from pg_retrieve.indexes import fill, stats
from pg_retrieve.indexes import store as index_store
from pg_retrieve.indexes.store import IndexingError

router = APIRouter()
# Registered before the document routes, whose `{name:path}/documents` would match it.
early = APIRouter()

INDEX = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"
IndexName = Annotated[str, Path(pattern=INDEX, max_length=100)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _error(exc: IndexingError) -> ApiError:
    return ApiError(exc.status, exc.error, exc.message, exc.detail)


# indexes (3.5) -----------------------------------------------------------------------------


@router.get("/collections/{name:path}/indexes")
async def list_indexes(name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.READ, "index.list")
    return {"indexes": [i.out() for i in await index_store.listing(conn, coll.id)]}


class IndexRequest(Body):
    name: str = Field(pattern=INDEX, max_length=100)
    chunker: str | None = None
    chunker_options: dict[str, Any] | None = None
    embedding: str | None = None
    normaliser: str | None = None
    lexicon: str | None = None
    lexical_backend: Literal["auto", "tsvector", "pg_textsearch"] | None = None
    fill: Literal["server", "none"] = "server"


@router.post("/collections/{name:path}/indexes", status_code=201)
async def create_index(
    name: str, body: IndexRequest, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "index.create")
    # omitted fields take index.defaults; an explicit null stays null (3.5)
    given = body.model_dump(include=set(index_store.FIELDS), exclude_unset=True)
    for key in ("chunker", "normaliser", "lexical_backend", "chunker_options"):
        if key in given and given[key] is None:
            del given[key]
    try:
        index = await index_store.create(
            conn, svc.config, coll.id, body.name, given, fill=body.fill
        )
    except IndexingError as exc:
        raise _error(exc) from exc
    await auth_store.audit(
        conn, who.principal_id, "index.create", "ok", collection=name, object_id=body.name
    )
    return {**index.out(), **await index_store.counts(conn, index.id)}


@router.post("/collections/{name:path}/indexes/{index}:retry")
async def retry_failed(
    name: str, index: IndexName, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.retry")
    try:
        found = await index_store.get(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
    cur = await conn.execute(
        "UPDATE document_index_state SET queued = true, attempts = 0, lease_until = NULL"
        " WHERE index_id = %s AND state = 'failed'",
        (found.id,),
    )
    return {"queued": cur.rowcount}


class EmbedRequest(Body):
    inputs: list[str] = Field(min_length=1)


@router.post("/collections/{name:path}/indexes/{index}:embed")
async def embed_inputs(
    name: str,
    index: IndexName,
    body: EmbedRequest,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    """The inputs embedded through the service's endpoint, as given (14.3)."""
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.embed")
    try:
        found = await index_store.get(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
    if found.embed_model is None:
        raise ApiError(422, "invalid", f"index {index} is lexical-only")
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


@router.get("/collections/{name:path}/indexes/{index}")
async def get_index(
    name: str, index: IndexName, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.READ, "index.get")
    try:
        found = await index_store.get(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
    return {
        **found.out(),
        **await index_store.counts(conn, found.id),
        "lex_stats": _stats_out(await stats.get(conn, found.id)),
    }


@early.get("/collections/{name:path}/indexes/{index}/documents")
async def index_documents(
    name: str,
    index: IndexName,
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
        found = await index_store.get(conn, coll.id, index)
        after = doc_store.decode_cursor(cursor) if cursor else None
    except IndexingError as exc:
        raise _error(exc) from exc
    except DocumentError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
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


@router.post("/collections/{name:path}/indexes/{index}:refresh-stats")
async def refresh_stats(
    name: str, index: IndexName, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    """Refresh the BM25 statistics now (6.5)."""
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.refresh_stats")
    try:
        found = await index_store.get(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
    if found.lexical_backend != "tsvector":
        raise ApiError(409, "no_statistics", f"index {index} does not use tsvector storage")
    if not await stats.refresh(conn, found.id, svc.config.lexical.bm25.refresh_timeout_s):
        raise ApiError(409, "busy", "the statistics of this index are being refreshed")
    return {"lex_stats": _stats_out(await stats.get(conn, found.id))}


@router.delete("/collections/{name:path}/indexes/{index}", status_code=204)
async def delete_index(
    name: str, index: IndexName, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> Response:
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "index.delete")
    try:
        await index_store.delete(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
    await auth_store.audit(
        conn, who.principal_id, "index.delete", "ok", collection=name, object_id=index
    )
    return Response(status_code=204)


class StatusRequest(Body):
    status: Literal["building", "ready", "retired"]


@router.put("/collections/{name:path}/indexes/{index}/status")
async def set_status(
    name: str,
    index: IndexName,
    body: StatusRequest,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "index.status")
    try:
        found = await index_store.set_status(conn, coll.id, index, body.status)
    except IndexingError as exc:
        raise _error(exc) from exc
    await auth_store.audit(
        conn,
        who.principal_id,
        "index.status",
        "ok",
        collection=name,
        object_id=index,
        detail={"status": body.status},
    )
    return found.out()


class DefaultRequest(Body):
    index: str = Field(pattern=INDEX, max_length=100)


@router.put("/collections/{name:path}/default-index")
async def set_default(
    name: str, body: DefaultRequest, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "index.default")
    try:
        found = await index_store.set_default(conn, coll.id, body.index)
    except IndexingError as exc:
        raise _error(exc) from exc
    await auth_store.audit(
        conn, who.principal_id, "index.default", "ok", collection=name, object_id=body.index
    )
    return found.out()


# chunk batches (10.4) ---------------------------------------------------------------------


class ChunkIn(Body):
    seq: int = Field(ge=0)
    char_start: int = Field(ge=0)
    char_end: int = Field(ge=0)
    part: Literal["text", "table"] = "text"
    heading_path: list[str] = []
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


@router.post("/collections/{name:path}/indexes/{index}/chunks")
async def post_chunks(
    name: str,
    index: IndexName,
    body: BatchRequest,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "index.chunks")
    try:
        found = await index_store.get(conn, coll.id, index)
    except IndexingError as exc:
        raise _error(exc) from exc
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
            found,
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
    return {"collection": name, "index": index, **result}
