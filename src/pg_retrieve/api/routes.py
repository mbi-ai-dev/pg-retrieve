"""Identity, tokens, collections and grants (docs/spec.md 1.5, 1.7, 11.2)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Response
from pydantic import Field, field_validator

from pg_retrieve import reading, registry
from pg_retrieve.api.deps import CallerDep, ConnDep, Service, ServiceDep
from pg_retrieve.api.errors import ApiError, Denied, forbidden, not_found
from pg_retrieve.auth import store
from pg_retrieve.auth.model import (
    Caller,
    Grant,
    Role,
    matches,
    valid_collection_name,
    valid_pattern,
)
from pg_retrieve.db.timeouts import allow_long
from pg_retrieve.documents import store as documents_store
from pg_retrieve.indexes import store as index_store
from pg_retrieve.plain import Body

router = APIRouter()

RoleName = Literal["read", "write", "admin"]


# identity and tokens --------------------------------------------------------------------


@router.get("/me")
async def me(who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    cur = await conn.execute(
        "SELECT subject, display_name, email FROM principals WHERE id = %s", (who.principal_id,)
    )
    row = await cur.fetchone()
    assert row is not None
    visible = await store.visible_collections(conn, who)
    return {
        "subject": row[0],
        "display_name": row[1],
        "email": row[2],
        "groups": [
            {
                "name": m.name,
                "source": m.source,
                "confirmed_at": m.confirmed_at.isoformat() if m.confirmed_at else None,
            }
            for m in who.memberships
        ],
        "service_admin": who.service_admin,
        "token": {
            "id": who.token_id,
            "label": who.token_label,
            "role_ceiling": str(who.role_ceiling) if who.role_ceiling else None,
            "collection_pattern": who.collection_pattern,
            **({"full_text": True} if who.full_text else {}),
        },
        "collections": [{"name": n, "role": str(r)} for n, (_, r) in visible.items()],
    }


class TokenRequest(Body):
    label: str = Field(min_length=1, max_length=100)
    expires_in_days: int | None = None
    role_ceiling: RoleName | None = None
    collection_pattern: str | None = None
    full_text: bool = False  # only for service administrators (1.13)

    @field_validator("collection_pattern")
    @classmethod
    def _pattern(cls, v: str | None) -> str | None:
        if v is not None and not valid_pattern(v):
            raise ValueError("a collection name, or a prefix followed by /*")
        return v


def _unrestricted(who: Caller) -> None:
    if who.restricted:
        raise forbidden("only an unrestricted token may manage tokens")


@router.get("/me/tokens")
async def my_tokens(who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    _unrestricted(who)
    return {"tokens": await store.list_tokens(conn, who.principal_id)}


@router.post("/me/tokens", status_code=201)
async def create_token(
    body: TokenRequest, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    _unrestricted(who)
    if body.full_text and not who.service_admin:
        raise forbidden(
            "only a service administrator may create a full_text token",
            Denied(who.principal_id, "token.create"),
        )
    full_text = {"full_text": True} if body.full_text else {}
    try:
        new = await store.create_token(
            conn,
            who.principal_id,
            body.label,
            svc.config.auth,
            expires_in_days=body.expires_in_days,
            role_ceiling=Role.parse(body.role_ceiling) if body.role_ceiling else None,
            collection_pattern=body.collection_pattern,
            full_text=body.full_text,
        )
    except store.AuthError as exc:
        raise ApiError(422, "invalid", str(exc)) from exc
    await store.audit(
        conn, who.principal_id, "token.create", "ok", object_id=str(new.id),
        detail=full_text or None,
    )  # fmt: skip
    return {
        "id": new.id,
        "token": new.token,
        "label": body.label,
        "expires_at": new.expires_at,
        "role_ceiling": body.role_ceiling,
        "collection_pattern": body.collection_pattern,
        **full_text,
    }


@router.delete("/me/tokens/{token_id}", status_code=204)
async def revoke_token(token_id: int, who: CallerDep, conn: ConnDep) -> Response:
    _unrestricted(who)
    if not await store.revoke_token(conn, who.principal_id, token_id):
        raise not_found("token")
    await store.audit(conn, who.principal_id, "token.revoke", "ok", object_id=str(token_id))
    return Response(status_code=204)


def registry_error(exc: registry.RegistryError) -> ApiError:
    return ApiError(exc.status, exc.error, exc.message, exc.detail)


# collections --------------------------------------------------------------------------


class CollectionRequest(Body):
    name: str = Field(max_length=200)
    description: str = ""
    profile: str = "generic@latest"

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not valid_collection_name(v):
            raise ValueError(
                "names are segments of letters, digits, '.', '_', '-' joined by '/',"
                " and no segment may be a reserved word such as 'grants'"
            )
        return v


def _collection_out(c: store.Collection, role: Role) -> dict[str, Any]:
    return {
        "name": c.name,
        "description": c.description,
        "profile": c.profile,
        "role": str(role),
        "created_at": c.created_at,
    }


async def require(
    svc: Service, conn: ConnDep, who: Caller, name: str, role: Role, action: str
) -> tuple[store.Collection, Role]:
    """404 when the collection is invisible, 403 when the role is too low (1.5)."""
    visible = await store.visible_collections(conn, who)
    if name not in visible:
        raise not_found("collection")
    coll, held = visible[name]
    if held < role:
        raise forbidden(f"needs {role} on {name}", Denied(who.principal_id, action, name))
    return coll, held


@router.get("/collections")
async def list_collections(who: CallerDep, conn: ConnDep, detail: bool = False) -> dict[str, Any]:
    if detail:  # as the MCP tool list_collections (4.9)
        return {"collections": await reading.list_collections(conn, who)}
    visible = await store.visible_collections(conn, who)
    return {"collections": [_collection_out(c, r) for c, r in visible.values()]}


@router.post("/collections", status_code=201)
async def create_collection(
    body: CollectionRequest, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    if not who.service_admin:
        raise forbidden(
            "creating collections needs a service administrator",
            Denied(who.principal_id, "collection.create", body.name),
        )
    try:
        profile = await registry.resolve(conn, "profiles", None, body.profile)
    except registry.RegistryError as exc:
        raise registry_error(exc) from exc
    cur = await conn.execute(
        "INSERT INTO collections (name, description, profile_id) VALUES (%s, %s, %s)"
        " ON CONFLICT (name) DO NOTHING RETURNING id, name, description, created_at",
        (body.name, body.description, profile.id),
    )
    row = await cur.fetchone()
    if row is None:
        raise ApiError(409, "exists", f"collection {body.name} exists")
    try:
        await index_store.create(conn, svc.config, row[0])
    except index_store.IndexingError as exc:
        raise ApiError(exc.status, exc.error, f"the index: {exc.message}", exc.detail) from exc
    await store.audit(conn, who.principal_id, "collection.create", "ok", collection=body.name)
    cid, cname, cdesc, created = row
    return _collection_out(store.Collection(cid, cname, cdesc, created, profile.ref), Role.ADMIN)


@router.get("/collections/{name:path}/grants")
async def collection_grants(
    name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    await require(svc, conn, who, name, Role.ADMIN, "grants.list")
    grants = [g for g in await store.list_grants(conn) if matches(g.pattern, name)]
    return {"grants": [_grant_out(g, inherited=g.pattern != name) for g in grants]}


class GrantRequest(Body):
    subject_kind: Literal["principal", "group"]
    subject: str = Field(min_length=1, max_length=200)
    role: RoleName


@router.post("/collections/{name:path}/grants", status_code=201)
async def grant_on_collection(
    name: str, body: GrantRequest, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> dict[str, Any]:
    await require(svc, conn, who, name, Role.ADMIN, "grant.put")
    grant = await store.put_grant(
        conn, body.subject_kind, body.subject, name, Role.parse(body.role), who.principal_id
    )
    await _audit_grant(conn, who, "grant.put", grant)
    return _grant_out(grant, inherited=False)


@router.delete("/collections/{name:path}/grants/{grant_id}", status_code=204)
async def revoke_on_collection(
    name: str, grant_id: int, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> Response:
    await require(svc, conn, who, name, Role.ADMIN, "grant.delete")
    existing = {g.id: g for g in await store.list_grants(conn)}
    grant = existing.get(grant_id)
    if grant is None or grant.pattern != name:
        raise not_found("grant on this collection")
    await store.delete_grant(conn, grant_id)
    await _audit_grant(conn, who, "grant.delete", grant)
    return Response(status_code=204)


@router.get("/collections/{name:path}")
async def get_collection(name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> Any:
    coll, role = await require(svc, conn, who, name, Role.READ, "collection.get")
    return _collection_out(coll, role)


class CollectionChange(Body):
    description: str | None = None
    profile: str | None = None


@router.patch("/collections/{name:path}")
async def change_collection(
    name: str, body: CollectionChange, who: CallerDep, conn: ConnDep, svc: ServiceDep
) -> Any:
    """Description and profile; a profile change re-derives every document (7.2)."""
    coll, role = await require(svc, conn, who, name, Role.ADMIN, "collection.change")
    if not await documents_store.lock_collection(conn, coll.id):  # deleted meanwhile
        raise not_found("collection")
    detail: dict[str, Any] = {}
    warnings: list[str] = []
    if body.description is not None:
        await conn.execute(
            "UPDATE collections SET description = %s WHERE id = %s", (body.description, coll.id)
        )
        detail["description"] = True
    if body.profile is not None:
        try:
            profile = await registry.resolve(conn, "profiles", coll.id, body.profile)
        except registry.RegistryError as exc:
            raise registry_error(exc) from exc
        assert profile.body is not None
        problems, warnings = await documents_store.rederive(conn, coll.id, profile.body)
        if problems:
            raise ApiError(
                422, "invalid_profile", "documents do not fit the profile", {"problems": problems}
            )
        await conn.execute(
            "UPDATE collections SET profile_id = %s WHERE id = %s", (profile.id, coll.id)
        )
        detail["profile"] = profile.ref
    await store.audit(
        conn, who.principal_id, "collection.change", "ok", collection=name, detail=detail
    )
    visible = await store.visible_collections(conn, who)
    return {**_collection_out(visible[name][0], role), "warnings": warnings}


@router.delete("/collections/{name:path}", status_code=204)
async def delete_collection(name: str, who: CallerDep, conn: ConnDep, svc: ServiceDep) -> Response:
    coll, _ = await require(svc, conn, who, name, Role.ADMIN, "collection.delete")
    await allow_long(conn)
    if not await documents_store.lock_collection(conn, coll.id):  # deleted meanwhile
        raise not_found("collection")
    await index_store.delete_collection(conn, coll.id)
    await store.audit(conn, who.principal_id, "collection.delete", "ok", collection=name)
    return Response(status_code=204)


# grants for service administrators ------------------------------------------------------


class PatternGrantRequest(GrantRequest):
    collection_pattern: str

    @field_validator("collection_pattern")
    @classmethod
    def _pattern(cls, v: str) -> str:
        if not valid_pattern(v):
            raise ValueError("a collection name, or a prefix followed by /*")
        return v


def _service_admin(who: Caller, action: str) -> None:
    if not who.service_admin:
        raise forbidden("needs a service administrator", Denied(who.principal_id, action))


@router.get("/grants")
async def all_grants(who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    _service_admin(who, "grants.list")
    return {"grants": [_grant_out(g) for g in await store.list_grants(conn)]}


@router.post("/grants", status_code=201)
async def put_grant(body: PatternGrantRequest, who: CallerDep, conn: ConnDep) -> dict[str, Any]:
    _service_admin(who, "grant.put")
    grant = await store.put_grant(
        conn,
        body.subject_kind,
        body.subject,
        body.collection_pattern,
        Role.parse(body.role),
        who.principal_id,
    )
    await _audit_grant(conn, who, "grant.put", grant)
    return _grant_out(grant)


@router.delete("/grants/{grant_id}", status_code=204)
async def delete_grant(grant_id: int, who: CallerDep, conn: ConnDep) -> Response:
    _service_admin(who, "grant.delete")
    grant = await store.delete_grant(conn, grant_id)
    if grant is None:
        raise not_found("grant")
    await _audit_grant(conn, who, "grant.delete", grant)
    return Response(status_code=204)


def _grant_out(g: Grant, inherited: bool | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": g.id,
        "subject_kind": g.subject_kind,
        "subject": g.subject,
        "collection_pattern": g.pattern,
        "role": str(g.role),
    }
    if inherited is not None:
        out["inherited"] = inherited
    return out


async def _audit_grant(conn: ConnDep, who: Caller, action: str, g: Grant) -> None:
    await store.audit(
        conn,
        who.principal_id,
        action,
        "ok",
        collection=g.pattern,
        object_id=str(g.id),
        detail={"subject_kind": g.subject_kind, "subject": g.subject, "role": str(g.role)},
    )
