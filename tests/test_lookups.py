"""The ldap and authentik group sources and the lookup cache (docs/spec.md 1.12)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import bonsai
import httpx
import pytest

from pg_retrieve.auth.lookups import (
    IN_CHAIN,
    AuthentikSource,
    GroupLookupError,
    LdapSource,
    Lookups,
    build,
    escape_filter,
)
from pg_retrieve.auth.model import Caller, Membership
from pg_retrieve.config import AuthConfig, AuthentikGroups, LdapGroups

USERS = "OU=Users,DC=test"
GROUPS = "OU=e-groups,DC=test"
ALICE = f"CN=alice,{USERS}"
FILTER = re.compile(r"^\((\w+)(:[\d.]+:)?=(.*)\)$")


def run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@dataclass
class Entry:
    dn: str
    attrs: dict[str, list[str]]

    def get(self, attr: str) -> list[str] | None:
        return self.attrs.get(attr)


class FakeDirectory:
    """Entries with `(attr=value)` filters, the in-chain rule and RFC 4515 unescaping."""

    def __init__(self) -> None:
        self.entries = [
            Entry(ALICE, {"cn": ["alice"]}),
            Entry(f"CN=bob,{USERS}", {"cn": ["bob"]}),
            Entry(f"CN=delphi-members,{GROUPS}", {"cn": ["delphi-members"], "member": [ALICE]}),
            Entry(f"CN=lep-archive,{GROUPS}", {"cn": ["lep-archive"], "member": [ALICE]}),
            Entry(f"CN=lep,{GROUPS}", {"cn": ["lep"], "member": [f"CN=lep-archive,{GROUPS}"]}),
            Entry(f"CN=other,{GROUPS}", {"cn": ["other"], "member": []}),
        ]
        self.down = False
        self.filters: list[str] = []

    def _match(self, base: str, filter_exp: str) -> list[Entry]:
        self.filters.append(filter_exp)
        m = FILTER.match(filter_exp)
        assert m, filter_exp
        attr, rule, raw = m.groups()
        value = re.sub(r"\\([0-9a-f]{2})", lambda x: chr(int(x.group(1), 16)), raw)
        under = [e for e in self.entries if e.dn.endswith(base)]
        if rule == IN_CHAIN[len("member") : -1]:
            reached, todo = set(), [value]
            while todo:
                dn = todo.pop()
                for e in under:
                    if dn in e.attrs.get(attr, []) and e.dn not in reached:
                        reached.add(e.dn)
                        todo.append(e.dn)
            return [e for e in under if e.dn in reached]
        return [e for e in under if value in e.attrs.get(attr, [])]

    async def search(self, base: str, filter_exp: str, attrs: list[str]) -> list[Any]:
        return list(self._match(base, filter_exp))

    async def paged(self, base: str, filter_exp: str, attrs: list[str]) -> AsyncIterator[Any]:
        for e in self._match(base, filter_exp):
            yield e

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[FakeDirectory]:
        if self.down:
            raise bonsai.ConnectionError("down")
        yield self


def ldap_cfg(**extra: Any) -> LdapGroups:
    return LdapGroups.model_validate(
        {
            "source": "ldap",
            "url": "ldaps://ldap.test",
            "user_base_dn": USERS,
            "user_filter": "(cn={username})",
            "base_dn": GROUPS,
            "prefix": "egroup:",
            **extra,
        }
    )


def test_ldap_finds_the_users_groups() -> None:
    d = FakeDirectory()
    src = LdapSource(ldap_cfg(), None, d.connect)
    assert run(src.lookup("alice")) == {"egroup:delphi-members", "egroup:lep-archive"}
    assert d.filters == ["(cn=alice)", f"(member={ALICE})"]
    assert run(src.lookup("bob")) == set()
    assert run(src.lookup("nobody")) == set()


def test_ldap_nested_follows_groups_of_groups() -> None:
    src = LdapSource(ldap_cfg(nested=True), None, FakeDirectory().connect)
    assert run(src.lookup("alice")) == {
        "egroup:delphi-members",
        "egroup:lep-archive",
        "egroup:lep",
    }


def test_ldap_escapes_values() -> None:
    d = FakeDirectory()
    d.entries.append(Entry(f"CN=*,{USERS}", {"cn": ["*"]}))
    src = LdapSource(ldap_cfg(), None, d.connect)
    assert run(src.lookup("alice)(cn=*")) == set()
    run(src.lookup("*"))
    assert d.filters[-2] == r"(cn=\2a)"  # the literal name, not a wildcard
    assert escape_filter("a(1)\\*\0") == r"a\281\29\5c\2a\00"
    nested = LdapSource(ldap_cfg(nested=True), None).group_filter("CN=a(1),OU=U")
    assert nested == r"(member:1.2.840.113556.1.4.1941:=CN=a\281\29,OU=U)"


def test_ldap_ca_file_falls_back_to_ssl_cert_file(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    assert LdapSource(ldap_cfg(), None).ca_file is None
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
    assert LdapSource(ldap_cfg(), None).ca_file == "/etc/ssl/certs/ca-certificates.crt"
    assert LdapSource(ldap_cfg(ca_file="/own.pem"), None).ca_file == "/own.pem"


def test_ldap_failure_is_a_lookup_error() -> None:
    d = FakeDirectory()
    d.down = True
    with pytest.raises(GroupLookupError):
        run(LdapSource(ldap_cfg(), None, d.connect).lookup("alice"))


def authentik(handler: Any) -> AuthentikSource:
    cfg = AuthentikGroups.model_validate(
        {"source": "authentik", "url": "https://ak.test/", "token_secret": "T", "prefix": "ak:"}
    )
    return AuthentikSource(cfg, "secret", httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_authentik_reads_groups_obj() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        user = {"username": "alice", "groups_obj": [{"name": "mbi-staff"}, {"name": ""}, {}]}
        return httpx.Response(200, json={"results": [user]})

    assert run(authentik(handler).lookup("alice")) == {"ak:mbi-staff"}
    assert str(seen[0].url).startswith("https://ak.test/api/v3/core/users/?username=alice")
    assert seen[0].headers["authorization"] == "Bearer secret"


def test_authentik_needs_exactly_one_user_and_fails_on_errors() -> None:
    def two(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [{}, {}]})

    assert run(authentik(two).lookup("a")) == set()

    def forbidden(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    with pytest.raises(GroupLookupError):
        run(authentik(forbidden).lookup("a"))


class FakeSource:
    def __init__(self, key: str = "ldap:egroup") -> None:
        self.key = key
        self.timeout_s = 1.0
        self.calls = 0
        self.fail = False

    async def lookup(self, username: str) -> set[str]:
        self.calls += 1
        if self.fail:
            raise GroupLookupError("down")
        return {f"egroup:{username}-team"}


def caller(username: str | None = "alice") -> Caller:
    return Caller(1, "cern:alice", frozenset({"local:x"}), None, "oidc:cern", None, None, False,
                  (Membership("local:x", "static"),), "cern", username)  # fmt: skip


def test_lookups_are_cached_and_make_admins() -> None:
    src = FakeSource()
    auth = AuthConfig.model_validate({"admins": ["egroup:alice-team"]})
    lk = Lookups(auth, None, {"cern": [src]})
    who = run(lk.extend(caller()))
    assert who.groups == {"local:x", "egroup:alice-team"}
    assert who.listed_admin
    run(lk.extend(caller()))
    assert src.calls == 1
    assert lk.status() == {"ldap:egroup": {"status": "ok", "last_failure": None}}


def test_requests_at_once_share_a_lookup() -> None:
    class Slow(FakeSource):
        async def lookup(self, username: str) -> set[str]:
            await asyncio.sleep(0.05)
            return await super().lookup(username)

    src = Slow()
    lk = Lookups(AuthConfig(group_cache_ttl=0), None, {"cern": [src]})

    async def go() -> None:
        first = asyncio.create_task(lk.extend(caller()))
        others = [asyncio.create_task(lk.extend(caller())) for _ in range(3)]
        await asyncio.sleep(0.01)
        first.cancel()  # a client that went away does not take the others with it
        for who in await asyncio.gather(*others):
            assert "egroup:alice-team" in who.groups
        assert src.calls == 1
        await lk.extend(caller())
        assert src.calls == 2

    run(go())


def test_failure_without_stored_groups_fails_closed() -> None:
    src = FakeSource()
    src.fail = True
    lk = Lookups(AuthConfig(), None, {"cern": [src]})
    who = run(lk.extend(caller()))
    assert who.groups == {"local:x"}
    assert lk.status()["ldap:egroup"]["status"] == "failing"


def test_no_user_name_or_other_issuer_gets_no_lookups() -> None:
    src = FakeSource()
    lk = Lookups(AuthConfig(), None, {"cern": [src]})
    assert run(lk.extend(caller(username=None))).groups == {"local:x"}
    other = Caller(2, "bob", frozenset(), 1, "t", None, None, False)
    assert run(lk.extend(other)) is other
    assert src.calls == 0


def test_build_needs_the_secrets() -> None:
    auth = AuthConfig.model_validate(
        {
            "issuers": {
                "mbi": {
                    "discovery": "https://ak.test/.well-known/openid-configuration",
                    "audiences": "pg-retrieve",
                    "groups": [
                        {
                            "source": "authentik",
                            "url": "https://ak.test",
                            "token_secret": "AK",
                            "prefix": "ak:",
                        },
                        ldap_cfg(bind_dn="cn=svc", bind_password_secret="LP").model_dump(),
                    ],
                }
            }
        }
    )
    lk = build(auth, None, {"AK": "t", "LP": "p"})
    assert [s.key for s in lk.by_issuer["mbi"]] == ["authentik:ak", "ldap:egroup"]
    run(lk.close())
    with pytest.raises(Exception, match="LP"):
        build(auth, None, {"AK": "t"})
