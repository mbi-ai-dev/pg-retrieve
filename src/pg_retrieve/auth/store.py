"""Database access for principals, tokens, groups, grants and audit (docs/spec.md 1)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pg_retrieve.auth.model import (
    Caller,
    Grant,
    Membership,
    Role,
    listed_admin,
    looks_like_token,
    new_token,
    token_hash,
)
from pg_retrieve.auth.oidc import claim, claim_groups
from pg_retrieve.config import AuthConfig, ClaimGroups, IssuerConfig, StaticGroups

LAST_USED_RESOLUTION = timedelta(minutes=1)


class AuthError(ValueError):
    """A request to change principals, tokens or grants that the rules forbid."""


# groups (1.4: the static source) -------------------------------------------------------


@dataclass(frozen=True)
class StaticSource:
    """Memberships from `group_members` and the optional YAML file, with the prefix."""

    prefix: str
    file_members: dict[str, frozenset[str]]  # subject -> group names without prefix

    @classmethod
    def from_config(cls, auth: AuthConfig) -> StaticSource | None:
        static = [g for g in auth.groups if isinstance(g, StaticGroups)]
        if not static:
            return None
        members: dict[str, set[str]] = {}
        if auth.static_file:
            data = yaml.safe_load(Path(auth.static_file).read_text(encoding="utf-8")) or {}
            if not isinstance(data, dict):
                raise ValueError(f"{auth.static_file}: expected a mapping of group to members")
            for group, subjects in data.items():
                for subject in subjects or []:
                    members.setdefault(str(subject), set()).add(str(group))
        return cls(static[0].prefix, {k: frozenset(v) for k, v in members.items()})

    async def groups(self, conn: AsyncConnection[Any], principal_id: int, subject: str) -> set[str]:
        cur = await conn.execute(
            "SELECT group_name FROM group_members WHERE principal_id = %s", (principal_id,)
        )
        names = {str(r[0]) for r in await cur.fetchall()} | self.file_members.get(subject, set())
        return {self.prefix + n for n in names}


# authentication (1.3, 1.7) -------------------------------------------------------------


async def authenticate(
    conn: AsyncConnection[Any],
    token: str,
    auth: AuthConfig,
    static: StaticSource | None,
) -> Caller | None:
    """The caller behind a pg-retrieve token, or None when the token is not valid."""
    if not looks_like_token(token):
        return None
    cur = await conn.execute(
        "SELECT t.id, t.label, t.role_ceiling, t.collection_pattern, t.last_used_at,"
        "       p.id, p.subject, p.issuer, p.signed_in_at, p.username,"
        "       t.full_text"
        "  FROM tokens t JOIN principals p ON p.id = t.principal_id"
        " WHERE t.hash = %s AND t.revoked_at IS NULL AND NOT p.disabled"
        "   AND (t.expires_at IS NULL OR t.expires_at > now())",
        (token_hash(token),),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    (
        token_id, label, ceiling, pattern, last_used,
        principal_id, subject, issuer, signed_in, user, full_text,
    ) = row  # fmt: skip
    now = datetime.now(UTC)
    if last_used is None or now - last_used > LAST_USED_RESOLUTION:
        await conn.execute("UPDATE tokens SET last_used_at = now() WHERE id = %s", (token_id,))
    found = await memberships(conn, auth, static, principal_id, subject)
    cfg = auth.issuers.get(issuer) if issuer else None
    fresh = signed_in is not None and now - signed_in <= timedelta(seconds=auth.claim_max_age)
    if cfg is not None and fresh:  # claim groups of the last sign-in (1.4)
        found += await stored_claim_groups(conn, principal_id, cfg)
    return _caller(
        auth, principal_id, subject, found, token_id, label, ceiling, pattern, issuer, user,
        full_text=bool(full_text),
    )  # fmt: skip


def _caller(
    auth: AuthConfig,
    principal_id: int,
    subject: str,
    found: list[Membership],
    token_id: int | None,
    label: str,
    ceiling: str | None = None,
    pattern: str | None = None,
    issuer: str | None = None,
    username: str | None = None,
    *,
    full_text: bool = False,
) -> Caller:
    groups = frozenset(m.name for m in found)
    return Caller(
        principal_id=principal_id,
        subject=subject,
        groups=groups,
        token_id=token_id,
        token_label=label,
        role_ceiling=Role.parse(ceiling) if ceiling else None,
        collection_pattern=pattern,
        listed_admin=listed_admin(subject, groups, auth.admins),
        memberships=tuple(sorted(found, key=lambda m: (m.name, m.source))),
        issuer=issuer,
        username=username,
        full_text=full_text,
    )


async def memberships(
    conn: AsyncConnection[Any],
    auth: AuthConfig,
    static: StaticSource | None,
    principal_id: int,
    subject: str,
) -> list[Membership]:
    """The groups every principal gets: those of `auth.groups` (1.12)."""
    if static is None:
        return []
    return [Membership(g, "static") for g in await static.groups(conn, principal_id, subject)]


def claim_source(src: ClaimGroups) -> str:
    """The `principal_groups.source` of a claim source."""
    return f"claim:{src.path}"


async def stored_claim_groups(
    conn: AsyncConnection[Any], principal_id: int, cfg: IssuerConfig
) -> list[Membership]:
    """The claim groups recorded at the last sign-in, for the issuer's current sources."""
    sources = {claim_source(s): s for s in cfg.groups if isinstance(s, ClaimGroups)}
    if not sources:
        return []
    cur = await conn.execute(
        "SELECT group_name, source, confirmed_at FROM principal_groups"
        " WHERE principal_id = %s AND source = ANY(%s)",
        (principal_id, list(sources)),
    )
    return [Membership(str(n), str(s), c) for n, s, c in await cur.fetchall()]


# OIDC principals (1.12) ----------------------------------------------------------------


async def principal_exists(conn: AsyncConnection[Any], subject: str) -> bool:
    cur = await conn.execute("SELECT 1 FROM principals WHERE subject = %s", (subject,))
    return await cur.fetchone() is not None


def oidc_subject(issuer: str, claims: Mapping[str, Any]) -> str:
    return f"{issuer}:{claims['sub']}"


def _text_claim(claims: Mapping[str, Any], path: str) -> str | None:
    value = claim(claims, path)
    return value if isinstance(value, str) and value else None


async def sign_in(
    conn: AsyncConnection[Any], issuer: str, cfg: IssuerConfig, claims: Mapping[str, Any]
) -> None:
    """Record a sign-in: the principal, its user name, name and email, and claim groups.

    A claim absent from the token keeps the stored value. Run in its own transaction.
    """
    cur = await conn.execute(
        "INSERT INTO principals (subject, issuer, username, display_name, email, signed_in_at)"
        " VALUES (%s, %s, %s, %s, %s, now())"
        " ON CONFLICT (subject) DO UPDATE SET issuer = EXCLUDED.issuer,"
        "   username = COALESCE(EXCLUDED.username, principals.username),"
        "   display_name = COALESCE(EXCLUDED.display_name, principals.display_name),"
        "   email = COALESCE(EXCLUDED.email, principals.email),"
        "   signed_in_at = now()"
        " RETURNING id",
        (
            oidc_subject(issuer, claims),
            issuer,
            _text_claim(claims, cfg.username_claim),
            _text_claim(claims, cfg.name_claim),
            _text_claim(claims, cfg.email_claim),
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    principal_id = int(row[0])
    for src in cfg.groups:
        if not isinstance(src, ClaimGroups):
            continue
        source = claim_source(src)
        await conn.execute(
            "DELETE FROM principal_groups WHERE principal_id = %s AND source = %s",
            (principal_id, source),
        )
        names = sorted(claim_groups(claims, src.path, src.prefix))
        if names:
            async with conn.cursor() as c:
                await c.executemany(
                    "INSERT INTO principal_groups (principal_id, group_name, source)"
                    " VALUES (%s, %s, %s)",
                    [(principal_id, n, source) for n in names],
                )


async def oidc_caller(
    conn: AsyncConnection[Any],
    auth: AuthConfig,
    static: StaticSource | None,
    issuer: str,
    claims: Mapping[str, Any],
) -> Caller | None:
    """The caller behind a verified OIDC token; None when the principal is disabled or
    has never been recorded."""
    subject = oidc_subject(issuer, claims)
    cur = await conn.execute("SELECT id, disabled FROM principals WHERE subject = %s", (subject,))
    row = await cur.fetchone()
    if row is None or row[1]:
        return None
    principal_id = int(row[0])
    found = await memberships(conn, auth, static, principal_id, subject)
    for src in auth.issuers[issuer].groups:
        if isinstance(src, ClaimGroups):  # from the token itself
            source = claim_source(src)
            found += [Membership(g, source) for g in claim_groups(claims, src.path, src.prefix)]
    username = _text_claim(claims, auth.issuers[issuer].username_claim)
    return _caller(
        auth, principal_id, subject, found, None, f"oidc:{issuer}", issuer=issuer, username=username
    )


# collections and rights (1.5) ----------------------------------------------------------


@dataclass(frozen=True)
class Collection:
    id: int
    name: str
    description: str
    created_at: datetime
    profile: str | None = None  # name@version


COLLECTION_SELECT = (
    "SELECT c.id, c.name, c.description, c.created_at, p.name || '@' || p.version"
    " FROM collections c LEFT JOIN profiles p ON p.id = c.profile_id"
)


async def grants_of(conn: AsyncConnection[Any], caller: Caller) -> list[Grant]:
    """The grants that can reach the caller."""
    cur = await conn.execute(
        "SELECT id, subject_kind, subject, collection_pattern, role FROM grants"
        " WHERE (subject_kind = 'principal' AND subject = %s)"
        "    OR (subject_kind = 'group' AND subject = ANY(%s))",
        (caller.subject, list(caller.groups)),
    )
    return [Grant(i, k, s, p, Role.parse(r)) for i, k, s, p, r in await cur.fetchall()]


async def visible_collections(
    conn: AsyncConnection[Any], caller: Caller
) -> dict[str, tuple[Collection, Role]]:
    """Every collection the caller can read, with the caller's role on it."""
    grants = await grants_of(conn, caller)
    cur = await conn.execute(COLLECTION_SELECT + " ORDER BY c.name")
    out: dict[str, tuple[Collection, Role]] = {}
    for row in await cur.fetchall():
        coll = Collection(*row)
        role = caller.role_on(coll.name, grants)
        if role is not None:
            out[coll.name] = (coll, role)
    return out


# principals, tokens and members (1.7) --------------------------------------------------


async def create_principal(
    conn: AsyncConnection[Any],
    subject: str,
    display_name: str | None = None,
    email: str | None = None,
) -> int:
    cur = await conn.execute(
        "INSERT INTO principals (subject, display_name, email) VALUES (%s, %s, %s)"
        " ON CONFLICT (subject) DO NOTHING RETURNING id",
        (subject, display_name, email),
    )
    row = await cur.fetchone()
    if row is None:
        raise AuthError(f"principal {subject!r} exists")
    return int(row[0])


async def principal_id(conn: AsyncConnection[Any], subject: str) -> int:
    cur = await conn.execute("SELECT id FROM principals WHERE subject = %s", (subject,))
    row = await cur.fetchone()
    if row is None:
        raise AuthError(f"no principal {subject!r}")
    return int(row[0])


async def set_disabled(conn: AsyncConnection[Any], subject: str, disabled: bool) -> None:
    pid = await principal_id(conn, subject)
    await conn.execute("UPDATE principals SET disabled = %s WHERE id = %s", (disabled, pid))


@dataclass(frozen=True)
class NewToken:
    id: int
    token: str
    expires_at: datetime


async def create_token(
    conn: AsyncConnection[Any],
    principal: int,
    label: str,
    auth: AuthConfig,
    *,
    expires_in_days: int | None = None,
    role_ceiling: Role | None = None,
    collection_pattern: str | None = None,
    full_text: bool = False,
) -> NewToken:
    """A new token. `full_text` (1.13) is for service administrators; the caller checks."""
    days = auth.token_default_days if expires_in_days is None else expires_in_days
    if not 1 <= days <= auth.token_max_days:
        raise AuthError(f"expiry must be between 1 and {auth.token_max_days} days")
    token = new_token()
    expires = datetime.now(UTC) + timedelta(days=days)
    cur = await conn.execute(
        "INSERT INTO tokens (principal_id, hash, label, expires_at, role_ceiling,"
        " collection_pattern, full_text) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (
            principal,
            token_hash(token),
            label,
            expires,
            str(role_ceiling) if role_ceiling else None,
            collection_pattern,
            full_text,
        ),
    )
    row = await cur.fetchone()
    assert row is not None
    return NewToken(int(row[0]), token, expires)


async def list_tokens(conn: AsyncConnection[Any], principal: int) -> list[dict[str, Any]]:
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT id, label, created_at, expires_at, last_used_at, role_ceiling,"
            " collection_pattern, revoked_at, full_text FROM tokens"
            " WHERE principal_id = %s ORDER BY id",
            (principal,),
        )
        rows = list(await cur.fetchall())
    for r in rows:  # named only on the tokens that carry it (1.13)
        if not r["full_text"]:
            del r["full_text"]
    return rows


async def revoke_token(conn: AsyncConnection[Any], principal: int, token_id: int) -> bool:
    cur = await conn.execute(
        "UPDATE tokens SET revoked_at = now()"
        " WHERE id = %s AND principal_id = %s AND revoked_at IS NULL RETURNING id",
        (token_id, principal),
    )
    return await cur.fetchone() is not None


async def list_all_tokens(
    conn: AsyncConnection[Any], principal: int | None = None
) -> list[dict[str, Any]]:
    """For operators: the tokens of one principal or of all, with owner and state."""
    async with conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            "SELECT t.id, p.subject, t.label, t.created_at, t.expires_at, t.last_used_at,"
            " t.role_ceiling, t.collection_pattern, t.full_text,"
            " CASE WHEN t.revoked_at IS NOT NULL THEN 'revoked'"
            " WHEN t.expires_at <= now() THEN 'expired'"
            " WHEN p.disabled THEN 'disabled' ELSE 'active' END AS state"
            " FROM tokens t JOIN principals p ON p.id = t.principal_id"
            " WHERE %(p)s::bigint IS NULL OR t.principal_id = %(p)s ORDER BY t.id",
            {"p": principal},
        )
        return list(await cur.fetchall())


async def revoke_any_token(conn: AsyncConnection[Any], token_id: int) -> str | None:
    """For operators: revoke a token of anyone; its owner, or None without a valid one."""
    cur = await conn.execute(
        "UPDATE tokens t SET revoked_at = now() FROM principals p"
        " WHERE t.id = %s AND p.id = t.principal_id AND t.revoked_at IS NULL RETURNING p.subject",
        (token_id,),
    )
    row = await cur.fetchone()
    return str(row[0]) if row else None


async def add_member(conn: AsyncConnection[Any], group: str, subject: str) -> None:
    pid = await principal_id(conn, subject)
    await conn.execute(
        "INSERT INTO group_members (group_name, principal_id) VALUES (%s, %s)"
        " ON CONFLICT DO NOTHING",
        (group, pid),
    )


async def remove_member(conn: AsyncConnection[Any], group: str, subject: str) -> bool:
    pid = await principal_id(conn, subject)
    cur = await conn.execute(
        "DELETE FROM group_members WHERE group_name = %s AND principal_id = %s RETURNING 1",
        (group, pid),
    )
    return await cur.fetchone() is not None


# grants ---------------------------------------------------------------------------------


async def put_grant(
    conn: AsyncConnection[Any],
    subject_kind: str,
    subject: str,
    pattern: str,
    role: Role,
    granted_by: int | None,
) -> Grant:
    """Create a grant, or change the role of the one with the same subject and pattern."""
    cur = await conn.execute(
        "INSERT INTO grants (subject_kind, subject, collection_pattern, role, granted_by)"
        " VALUES (%s, %s, %s, %s, %s)"
        " ON CONFLICT (subject_kind, subject, collection_pattern)"
        " DO UPDATE SET role = EXCLUDED.role, granted_by = EXCLUDED.granted_by"
        " RETURNING id",
        (subject_kind, subject, pattern, str(role), granted_by),
    )
    row = await cur.fetchone()
    assert row is not None
    return Grant(int(row[0]), subject_kind, subject, pattern, role)


async def list_grants(conn: AsyncConnection[Any]) -> list[Grant]:
    cur = await conn.execute(
        "SELECT id, subject_kind, subject, collection_pattern, role FROM grants ORDER BY id"
    )
    return [Grant(i, k, s, p, Role.parse(r)) for i, k, s, p, r in await cur.fetchall()]


async def delete_grant(conn: AsyncConnection[Any], grant_id: int) -> Grant | None:
    cur = await conn.execute(
        "DELETE FROM grants WHERE id = %s"
        " RETURNING id, subject_kind, subject, collection_pattern, role",
        (grant_id,),
    )
    row = await cur.fetchone()
    if row is None:
        return None
    i, k, s, p, r = row
    return Grant(i, k, s, p, Role.parse(r))


# audit (1.8) ------------------------------------------------------------------------------


async def audit(
    conn: AsyncConnection[Any],
    principal: int | None,
    action: str,
    outcome: str,
    *,
    collection: str | None = None,
    object_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    await conn.execute(
        "INSERT INTO audit (principal_id, action, collection, object_id, outcome, detail)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (principal, action, collection, object_id, outcome, Jsonb(detail) if detail else None),
    )
