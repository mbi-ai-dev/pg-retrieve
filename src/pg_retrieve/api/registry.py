"""Lexicon and profile endpoints, service-wide and per collection (docs/spec.md 2.6, 7.2).

The same eight routes for each kind. Registered before the collection routes, whose
`{name:path}` would otherwise take `<c>/lexicons/...` for a collection name.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict

from pg_retrieve import normalising, registry
from pg_retrieve.api.deps import CallerDep, ConnDep, Service, ServiceDep
from pg_retrieve.api.errors import ApiError, Denied, forbidden, not_found
from pg_retrieve.api.routes import registry_error, require
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Caller, Role
from pg_retrieve.normalising import cases
from pg_retrieve.registry import Kind

router = APIRouter()

RESERVED_NAMES = {"check"}  # POST /lexicons/check runs a cases file (2.5)


async def _body(request: Request, svc: Service) -> Any:
    raw = await request.body()
    limit = svc.config.lexicon.max_bytes
    if len(raw) > limit:
        raise ApiError(413, "too_large", f"the body exceeds {limit} bytes")
    try:
        return json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApiError(422, "invalid", f"the body is not JSON: {exc}") from exc


def _service_admin(who: Caller, action: str) -> None:
    if not who.service_admin:
        raise forbidden("needs a service administrator", Denied(who.principal_id, action))


def _add(kind: Kind) -> None:
    single = kind[:-1]

    async def upload(
        conn: ConnDep, who: Caller, collection_id: int | None, name: str, body: Any, scope: str
    ) -> dict[str, Any]:
        if name in RESERVED_NAMES:
            raise ApiError(422, "invalid", f"{name!r} is a reserved name")
        try:
            entry, created = await registry.upload(
                conn, kind, collection_id, name, body, who.principal_id
            )
        except registry.RegistryError as exc:
            raise registry_error(exc) from exc
        if created:
            await auth_store.audit(
                conn,
                who.principal_id,
                f"{single}.upload",
                "ok",
                collection=scope,
                object_id=entry.ref,
            )
        return {**entry.out(), "created": created}

    async def fetch(conn: ConnDep, collection_id: int | None, name: str, version: str) -> Any:
        entry = await registry.fetch(conn, kind, collection_id, name, version)
        if entry is None:
            raise not_found(single)
        return entry.out(with_body=True)

    async def delete(
        conn: ConnDep, who: Caller, collection_id: int | None, name: str, version: str, scope: str
    ) -> Response:
        try:
            entry = await registry.delete(conn, kind, collection_id, name, version)
        except registry.RegistryError as exc:
            raise registry_error(exc) from exc
        await auth_store.audit(
            conn, who.principal_id, f"{single}.delete", "ok", collection=scope, object_id=entry.ref
        )
        return Response(status_code=204)

    # service scope ------------------------------------------------------------------

    @router.get(f"/{kind}", name=f"list_service_{kind}")
    async def list_service(who: CallerDep, conn: ConnDep) -> dict[str, Any]:
        return {kind: [e.out() for e in await registry.listing(conn, kind, None)]}

    @router.post(f"/{kind}/{{name}}", name=f"upload_service_{single}")
    async def upload_service(
        name: str,
        request: Request,
        who: CallerDep,
        conn: ConnDep,
        svc: ServiceDep,
        response: Response,
    ) -> dict[str, Any]:
        _service_admin(who, f"{single}.upload")
        out = await upload(conn, who, None, name, await _body(request, svc), "service")
        response.status_code = 201 if out["created"] else 200
        return out

    @router.get(f"/{kind}/{{name}}/{{version}}", name=f"get_service_{single}")
    async def get_service(name: str, version: str, who: CallerDep, conn: ConnDep) -> Any:
        return await fetch(conn, None, name, version)

    @router.delete(
        f"/{kind}/{{name}}/{{version}}", status_code=204, name=f"delete_service_{single}"
    )
    async def delete_service(name: str, version: str, who: CallerDep, conn: ConnDep) -> Response:
        _service_admin(who, f"{single}.delete")
        return await delete(conn, who, None, name, version, "service")

    # collection scope ----------------------------------------------------------------

    @router.get(f"/collections/{{c:path}}/{kind}", name=f"list_collection_{kind}")
    async def list_collection(c: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> Any:
        coll, _ = await require(svc, conn, who, c, Role.READ, f"{single}.list")
        return {kind: [e.out() for e in await registry.listing(conn, kind, coll.id)]}

    @router.post(f"/collections/{{c:path}}/{kind}/{{name}}", name=f"upload_collection_{single}")
    async def upload_collection(
        c: str,
        name: str,
        request: Request,
        who: CallerDep,
        conn: ConnDep,
        svc: ServiceDep,
        response: Response,
    ) -> dict[str, Any]:
        coll, _ = await require(svc, conn, who, c, Role.ADMIN, f"{single}.upload")
        out = await upload(conn, who, coll.id, name, await _body(request, svc), c)
        response.status_code = 201 if out["created"] else 200
        return out

    @router.get(
        f"/collections/{{c:path}}/{kind}/{{name}}/{{version}}", name=f"get_collection_{single}"
    )
    async def get_collection(
        c: str, name: str, version: str, who: CallerDep, conn: ConnDep, svc: ServiceDep
    ) -> Any:
        coll, _ = await require(svc, conn, who, c, Role.READ, f"{single}.get")
        return await fetch(conn, coll.id, name, version)

    @router.delete(
        f"/collections/{{c:path}}/{kind}/{{name}}/{{version}}",
        status_code=204,
        name=f"delete_collection_{single}",
    )
    async def delete_collection(
        c: str, name: str, version: str, who: CallerDep, conn: ConnDep, svc: ServiceDep
    ) -> Response:
        coll, _ = await require(svc, conn, who, c, Role.ADMIN, f"{single}.delete")
        return await delete(conn, who, coll.id, name, version, c)


# checking a lexicon with a cases file (2.5) -------------------------------------------


class CheckBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lexicon: str | dict[str, Any] | None = None  # name@version, or the lexicon itself
    cases: dict[str, Any]
    normaliser: str = "physics"
    collection: str | None = None  # where a reference is resolved first


@router.post("/lexicons/check")
async def check_lexicon(
    body: CheckBody, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    """Run a cases file through the normaliser and the database tokeniser; stores nothing."""
    visible = await auth_store.visible_collections(conn, who)
    if not who.service_admin and not any(r >= Role.ADMIN for _, r in visible.values()):
        raise forbidden("needs admin on a collection", Denied(who.principal_id, "lexicon.check"))
    collection_id = None
    if body.collection is not None:
        coll, _ = await require(svc, conn, who, body.collection, Role.READ, "lexicon.check")
        collection_id = coll.id
    ref = None
    lexicon: dict[str, Any] | None
    if isinstance(body.lexicon, str):
        try:
            entry = await registry.resolve(conn, "lexicons", collection_id, body.lexicon)
        except registry.RegistryError as exc:
            raise registry_error(exc) from exc
        lexicon, ref = entry.body, entry.ref
    else:
        lexicon = body.lexicon
        if lexicon is not None:
            if len(json.dumps(lexicon).encode()) > svc.config.lexicon.max_bytes:
                raise ApiError(413, "too_large", "the lexicon exceeds lexicon.max_bytes")
            problems = registry.validate_lexicon(lexicon, who.service_admin)
            if problems:
                raise ApiError(422, "invalid", "the lexicon was rejected", {"problems": problems})
    problems = cases.shape_problems(body.cases)
    if problems:
        raise ApiError(422, "invalid", "the cases were rejected", {"problems": problems})
    try:
        norm = normalising.build(body.normaliser, lexicon)
    except normalising.NormaliserError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    failures = cases.python_failures(norm, body.cases)
    failures += await cases.database_failures(conn, norm, body.cases)
    return {
        "normaliser": body.normaliser,
        "normaliser_version": norm.version,
        "lexicon": ref,
        "passed": not failures,
        "failures": failures,
    }


for _kind in registry.KINDS:
    _add(_kind)
