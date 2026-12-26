"""Document endpoints (docs/spec.md 10.2, 10.5, 10.6, 11.2).

Registered before the collection routes: `{name:path}` would otherwise swallow
`<collection>/documents/<id>`.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from pg_retrieve import access, reading
from pg_retrieve.api.deps import CallerDep, ConnDep, ServiceDep
from pg_retrieve.api.errors import ApiError, not_found, service_error
from pg_retrieve.api.routes import require
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Role
from pg_retrieve.documents import store
from pg_retrieve.documents.store import DocumentError, PutRequest
from pg_retrieve.indexes import fill
from pg_retrieve.indexes.store import IndexingError
from pg_retrieve.search.scope import ScopeError

router = APIRouter()

DOC_ID = r"^[A-Za-z0-9._:-]+$"
SHA256 = r"^[0-9a-f]{64}$"


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page(Body):
    page: int | None  # null: an unknown stretch (docs/spec.md 9.2)
    start: int


class DocumentBody(Body):
    text: str
    metadata: dict[str, Any] | None = None
    aliases: list[str] | None = None
    pages: list[Page] | None = None
    source: dict[str, Any] | None = None
    if_version: str | None = Field(None, pattern=SHA256)
    fill: Literal["server", "none"] = "server"
    origin: Literal["api", "ingest"] = "api"


def _error(exc: DocumentError) -> ApiError:
    return ApiError(exc.status, exc.error, exc.message, exc.detail)


@router.put("/collections/{name:path}/documents/{doc_id}")
async def put_document(
    name: str,
    doc_id: Annotated[str, Path(pattern=DOC_ID, max_length=300)],
    body: DocumentBody,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "document.put")
    req = PutRequest(
        text=body.text,
        metadata=body.metadata,
        aliases=body.aliases,
        pages=[p.model_dump() for p in body.pages] if body.pages is not None else None,
        source=body.source,
        if_version=body.if_version,
        origin=body.origin,
    )
    try:
        result = await store.put(
            conn, coll.id, doc_id, req, who.principal_id, svc.config.ingest.max_chars
        )
    except DocumentError as exc:
        raise _error(exc) from exc
    try:
        state = await fill.on_put(
            conn,
            svc.embedders,
            coll.id,
            result.document_id,
            result.previous_version != result.version,
            body.fill,
            retitled=result.retitled,
        )
    except IndexingError as exc:
        raise ApiError(exc.status, exc.error, exc.message, exc.detail) from exc
    return {
        "collection": name,
        "doc_id": result.doc_id,
        "version": result.version,
        "metadata_hash": result.metadata_hash,
        "changed": result.changed,
        "created": result.created,
        "warnings": result.warnings,
        "state": state,
    }


@router.delete("/collections/{name:path}/documents/{doc_id}", status_code=204)
async def delete_document(
    name: str,
    doc_id: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    if_match: Annotated[str | None, Header()] = None,
) -> Response:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "document.delete")
    try:
        await store.delete(conn, coll.id, doc_id, who.principal_id, _etag(if_match))
    except DocumentError as exc:
        raise _error(exc) from exc
    return Response(status_code=204)


class DeleteMany(Body):
    doc_ids: list[str] = Field(max_length=100_000)
    force: bool = False


@router.post("/collections/{name:path}/documents:delete")
async def delete_documents(
    name: str, body: DeleteMany, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "document.delete_many")
    try:
        return await store.delete_many(
            conn,
            coll.id,
            body.doc_ids,
            who.principal_id,
            svc.config.ingest.prune_max_fraction,
            body.force,
        )
    except DocumentError as exc:
        raise _error(exc) from exc


class ManifestEntry(Body):
    doc_id: str
    version: str
    metadata_hash: str


class DiffBody(Body):
    manifest: list[ManifestEntry] = Field(max_length=1_000_000)
    allow_prune: bool = False


@router.post("/collections/{name:path}/diff")
async def diff(
    name: str, body: DiffBody, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.WRITE, "document.diff")
    entries = [(e.doc_id, e.version, e.metadata_hash) for e in body.manifest]
    return await store.diff(
        conn, coll.id, entries, body.allow_prune, svc.config.ingest.prune_max_fraction
    )


@router.get("/collections/{name:path}/documents/{ref:path}/outline")
async def get_outline(name: str, ref: str, who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    try:
        return await reading.outline(conn, who, ref, collection=name)
    except ScopeError as exc:
        raise service_error(exc) from exc


@router.get("/collections/{name:path}/documents/{ref:path}")  # DOIs contain "/"
async def get_document(
    name: str,
    ref: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    lines: str | None = None,
    section: Annotated[list[str] | None, Query()] = None,
    pages: str | None = None,
    max_chars: Annotated[int | None, Query(ge=1, le=1_000_000)] = None,
    numbered: bool = False,
) -> dict[str, Any]:
    """The whole document with its metadata, or a bounded read with a selector (4.9)."""
    if lines or section or pages or max_chars:
        try:
            raw: dict[str, Any] = {}
            if lines:
                raw["lines"] = reading.parse_range(lines, "lines")
            if section:
                raw["section"] = section[0] if len(section) == 1 else section
            if pages:
                raw["pages"] = reading.parse_range(pages, "pages")
            return await reading.read(
                conn,
                who,
                ref,
                collection=name,
                sel=reading.selector(raw),
                max_chars=max_chars or svc.config.mcp.max_chars,
                numbered=numbered,
                restricted=svc.config.access.restricted_text,
            )
        except ScopeError as exc:
            raise service_error(exc) from exc
    coll, role = await require(svc, conn, who, name, Role.READ, "document.get")
    doc = await store.find(conn, coll.id, ref)
    if doc is None:
        raise not_found("document")
    rel = access.release(svc.config.access.restricted_text, who, role, doc["fields"])
    return {
        "collection": name,
        "doc_id": doc["doc_id"],
        "title": doc["title"],
        "version": doc["version"],
        "metadata_hash": doc["metadata_hash"],
        "metadata": doc["metadata"],
        "fields": doc["fields"],
        "aliases": doc["aliases"],
        "source": doc["source"],
        "pages": doc["pages"],
        "n_lines": doc["n_lines"],
        "n_chars": doc["n_chars"],
        "n_pages": doc["n_pages"],
        "origin": doc["origin"],
        "created_at": doc["created_at"],
        "updated_at": doc["updated_at"],
        "text": rel.full(doc["text"]),
        **rel.marks,
    }


@router.get("/collections/{name:path}/documents")
async def list_documents(
    name: str,
    who: CallerDep,
    conn: ConnDep,
    svc: ServiceDep,
    limit: Annotated[int, Query(ge=1, le=10_000)] = 1000,
    cursor: str | None = None,
    fields: str | None = None,
) -> dict[str, Any]:
    coll, _ = await require(svc, conn, who, name, Role.READ, "document.list")
    if fields not in (None, "hash"):
        raise ApiError(422, "invalid", "fields: only 'hash' is supported so far")
    try:
        after = store.decode_cursor(cursor) if cursor else None
    except DocumentError as exc:
        raise _error(exc) from exc
    rows, nxt = await store.listing(conn, coll.id, limit, after)
    return {"documents": rows, "next": nxt}


@router.get("/changes")
async def changes(
    who: CallerDep,
    conn: ConnDep,
    collection: str | None = None,
    after: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
) -> dict[str, Any]:
    visible = await auth_store.visible_collections(conn, who)
    if collection is not None:
        if collection not in visible:
            raise not_found("collection")
        scope = {visible[collection][0].id: collection}
    else:
        scope = {c.id: n for n, (c, _) in visible.items()}
    rows, nxt = await store.changes(conn, scope, after, limit)
    return {"changes": rows, "next": nxt}


def _etag(value: str | None) -> str | None:
    """`If-Match: "<version>"` or a bare version."""
    if value is None:
        return None
    return value.strip().strip('"')
