"""Group sources looked up by user name: `ldap` and `authentik` (docs/spec.md 1.4, 1.12).

Results are cached in process per source and user name for `auth.group_cache_ttl`,
and each fresh result replaces the source's rows in `principal_groups`. When a lookup
fails, the stored rows are used while younger than `auth.lookup_stale_max`; after that
the source gives nothing (fail closed).
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from psycopg_pool import AsyncConnectionPool

from pg_retrieve.auth.model import Caller, Membership, listed_admin
from pg_retrieve.config import AuthConfig, AuthentikGroups, LdapGroups, read_secret

log = logging.getLogger("pg_retrieve.auth.lookups")

IN_CHAIN = "member:1.2.840.113556.1.4.1941:="  # Active Directory's transitive membership
PAGE_SIZE = 500


class GroupLookupError(Exception):
    """A lookup that could not be completed (unreachable, refused, malformed)."""


class Source(Protocol):
    key: str  # `principal_groups.source`
    timeout_s: float

    async def lookup(self, username: str) -> set[str]:
        """The user's groups with the source's prefix; raises `GroupLookupError`."""
        ...


# ldap -----------------------------------------------------------------------------------


class Directory(Protocol):
    """The two searches the source makes, on an open connection (bonsai's async API)."""

    async def search(self, base: str, filter_exp: str, attrs: list[str]) -> list[Any]: ...

    def paged(self, base: str, filter_exp: str, attrs: list[str]) -> AsyncIterator[Any]: ...


Connect = Callable[[], AbstractAsyncContextManager[Directory]]


class _Bonsai:
    """A `Directory` over a bonsai async connection."""

    def __init__(self, conn: Any, timeout_s: float) -> None:
        self.conn = conn
        self.timeout_s = timeout_s

    async def search(self, base: str, filter_exp: str, attrs: list[str]) -> list[Any]:
        import bonsai

        scope = bonsai.LDAPSearchScope.SUBTREE
        return list(await self.conn.search(base, scope, filter_exp, attrs, self.timeout_s))

    async def paged(self, base: str, filter_exp: str, attrs: list[str]) -> AsyncIterator[Any]:
        import bonsai

        scope = bonsai.LDAPSearchScope.SUBTREE
        pages = await self.conn.paged_search(
            base, scope, filter_exp, attrs, self.timeout_s, page_size=PAGE_SIZE
        )
        async for entry in pages:
            yield entry


class LdapSource:
    """Find the user's entry, then the groups whose filter matches its DN (1.12)."""

    def __init__(self, cfg: LdapGroups, password: str | None, connect: Connect | None = None):
        self.cfg = cfg
        self.key = f"ldap:{cfg.prefix.rstrip(':')}"
        self.timeout_s = cfg.timeout_ms / 1000
        self.password = password
        self.connect = connect or self._connect

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[Directory]:
        import bonsai

        cfg = self.cfg
        secure = cfg.url.lower().startswith("ldaps://")
        client = bonsai.LDAPClient(cfg.url, tls=not secure)  # tls: StartTLS on ldap://
        client.set_cert_policy("demand")
        if self.ca_file:
            client.set_ca_cert(self.ca_file)
        if cfg.bind_dn:
            client.set_credentials("SIMPLE", user=cfg.bind_dn, password=self.password)
        async with client.connect(is_async=True, timeout=self.timeout_s) as conn:
            yield _Bonsai(conn, self.timeout_s)

    @property
    def ca_file(self) -> str | None:
        """`ca_file`, else `SSL_CERT_FILE`, else None for libldap's default (16.4)."""
        return self.cfg.ca_file or os.environ.get("SSL_CERT_FILE") or None

    def group_filter(self, user_dn: str) -> str:
        f = self.cfg.group_filter
        if self.cfg.nested:
            f = f.replace("(member=", f"({IN_CHAIN}")
        return f.replace("{user_dn}", escape_filter(user_dn))

    async def lookup(self, username: str) -> set[str]:
        import bonsai

        cfg = self.cfg
        attr = cfg.group_name_attr
        try:
            async with self.connect() as d:
                user_filter = cfg.user_filter.replace("{username}", escape_filter(username))
                users = await d.search(cfg.user_base_dn or cfg.base_dn, user_filter, ["1.1"])
                if len(users) != 1:
                    return set()
                names: set[str] = set()
                groups = self.group_filter(str(users[0].dn))
                async for entry in d.paged(cfg.base_dn, groups, [attr]):
                    values = entry.get(attr) or []
                    names.update(cfg.prefix + v for v in values if isinstance(v, str) and v)
                return names
        except bonsai.LDAPError as exc:
            raise GroupLookupError(type(exc).__name__) from exc


def escape_filter(value: str) -> str:
    """RFC 4515 escaping for a value put into a search filter."""
    out = []
    for ch in value:
        if ch in "*()\\\0":
            out.append(f"\\{ord(ch):02x}")
        else:
            out.append(ch)
    return "".join(out)


# authentik ------------------------------------------------------------------------------


class AuthentikSource:
    """`GET {url}/api/v3/core/users/?username=` with a service token (1.12)."""

    def __init__(self, cfg: AuthentikGroups, token: str, client: httpx.AsyncClient):
        self.cfg = cfg
        self.key = f"authentik:{cfg.prefix.rstrip(':')}"
        self.timeout_s = 5.0
        self.token = token
        self.client = client

    async def lookup(self, username: str) -> set[str]:
        url = self.cfg.url.rstrip("/") + "/api/v3/core/users/"
        try:
            r = await self.client.get(
                url,
                params={"username": username, "include_groups": "true"},
                headers={"Authorization": f"Bearer {self.token}"},
                timeout=self.timeout_s,
            )
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise GroupLookupError(type(exc).__name__) from exc
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            raise GroupLookupError("unexpected response")
        if len(results) != 1 or not isinstance(results[0], dict):
            return set()
        groups = results[0].get("groups_obj") or []
        names = {g.get("name") for g in groups if isinstance(g, dict)}
        return {self.cfg.prefix + n for n in names if isinstance(n, str) and n}


# the resolver ---------------------------------------------------------------------------


@dataclass
class _State:
    last_failure: datetime | None = None
    error: str | None = None


@dataclass
class Lookups:
    """The lookup sources of every issuer, with the cache and the failure state."""

    auth: AuthConfig
    pool: AsyncConnectionPool | None
    by_issuer: Mapping[str, list[Source]]
    client: httpx.AsyncClient | None = None
    _cache: dict[tuple[str, str], tuple[set[str], datetime, float]] = field(default_factory=dict)
    _state: dict[str, _State] = field(default_factory=dict)
    _running: dict[tuple[str, str, int], asyncio.Task[list[Membership]]] = field(
        default_factory=dict
    )

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    def status(self) -> dict[str, dict[str, str | None]]:
        out: dict[str, dict[str, str | None]] = {}
        for sources in self.by_issuer.values():
            for s in sources:
                st = self._state.get(s.key, _State())
                out[s.key] = {
                    "status": "failing" if st.error else "ok",
                    "last_failure": st.last_failure.isoformat() if st.last_failure else None,
                }
        return out

    async def extend(self, who: Caller) -> Caller:
        """The caller with the groups of its issuer's lookup sources added."""
        sources = self.by_issuer.get(who.issuer or "", [])
        if not sources:
            return who
        if not who.username:
            log.info("no user name for group lookups", extra={"subject": who.subject})
            return who
        found = list(who.memberships)
        for s in sources:
            found += await self._groups(s, who.principal_id, who.username)
        groups = frozenset(m.name for m in found)
        return replace(
            who,
            groups=groups,
            memberships=tuple(sorted(found, key=lambda m: (m.name, m.source))),
            listed_admin=listed_admin(who.subject, groups, self.auth.admins),
        )

    async def _groups(self, s: Source, principal_id: int, username: str) -> list[Membership]:
        key = (s.key, username)
        hit = self._cache.get(key)
        if hit is not None and hit[2] > time.monotonic():
            return [Membership(n, s.key, hit[1]) for n in sorted(hit[0])]
        # requests at the same time share one lookup; one that is cancelled leaves it running
        run = (s.key, username, principal_id)
        task = self._running.get(run)
        if task is None:
            task = asyncio.create_task(self._fresh(s, principal_id, username))
            self._running[run] = task
            task.add_done_callback(lambda _: self._running.pop(run, None))
        return await asyncio.shield(task)

    async def _fresh(self, s: Source, principal_id: int, username: str) -> list[Membership]:
        state = self._state.setdefault(s.key, _State())
        try:
            names = await asyncio.wait_for(s.lookup(username), s.timeout_s)
        except (GroupLookupError, TimeoutError) as exc:
            state.error = type(exc).__name__ if isinstance(exc, TimeoutError) else str(exc)
            state.last_failure = datetime.now(UTC)
            log.warning("group lookup failed", extra={"source": s.key, "error": state.error})
            return await self._stored(s.key, principal_id)
        state.error = None
        now = datetime.now(UTC)
        self._cache[(s.key, username)] = (names, now, time.monotonic() + self.auth.group_cache_ttl)
        await self._store(s.key, principal_id, names)
        return [Membership(n, s.key, now) for n in sorted(names)]

    async def _store(self, source: str, principal_id: int, names: set[str]) -> None:
        if self.pool is None:
            return
        async with self.pool.connection() as conn:
            cur = await conn.execute(  # another replica may be storing them too
                "SELECT 1 FROM principals WHERE id = %s FOR NO KEY UPDATE", (principal_id,)
            )
            if await cur.fetchone() is None:  # deleted meanwhile
                return
            await conn.execute(
                "DELETE FROM principal_groups WHERE principal_id = %s AND source = %s",
                (principal_id, source),
            )
            if names:
                async with conn.cursor() as c:
                    await c.executemany(
                        "INSERT INTO principal_groups (principal_id, group_name, source)"
                        " VALUES (%s, %s, %s)",
                        [(principal_id, n, source) for n in sorted(names)],
                    )

    async def _stored(self, source: str, principal_id: int) -> list[Membership]:
        """The last result while younger than `lookup_stale_max`, else nothing."""
        if self.pool is None:
            return []
        oldest = datetime.now(UTC) - timedelta(seconds=self.auth.lookup_stale_max)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT group_name, confirmed_at FROM principal_groups"
                " WHERE principal_id = %s AND source = %s AND confirmed_at > %s",
                (principal_id, source, oldest),
            )
            return [Membership(str(n), source, c) for n, c in await cur.fetchall()]


def build(
    auth: AuthConfig,
    pool: AsyncConnectionPool | None,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    ldap_connect: Mapping[str, Connect] | None = None,
) -> Lookups:
    """The lookup sources of the configured issuers. `ldap_connect` maps a source key to
    a connection factory (tests)."""
    client: httpx.AsyncClient | None = None
    by_issuer: dict[str, list[Source]] = {}
    for name, issuer in auth.issuers.items():
        sources: list[Source] = []
        for src in issuer.groups:
            if isinstance(src, LdapGroups):
                _require_bonsai()
                password = (
                    read_secret(src.bind_password_secret, env) if src.bind_password_secret else None
                )
                ldap = LdapSource(src, password)
                if ldap_connect and ldap.key in ldap_connect:
                    ldap.connect = ldap_connect[ldap.key]
                sources.append(ldap)
            elif isinstance(src, AuthentikGroups):
                client = client or httpx.AsyncClient(transport=transport, follow_redirects=False)
                sources.append(AuthentikSource(src, read_secret(src.token_secret, env), client))
        if sources:
            by_issuer[name] = sources
    return Lookups(auth, pool, by_issuer, client)


def _require_bonsai() -> Any:
    try:
        import bonsai
    except ImportError as exc:
        raise RuntimeError("an ldap group source needs bonsai: install pg-retrieve[ldap]") from exc
    return bonsai
