"""Lookup groups through a sign-in and a personal token (docs/spec.md 1.12)."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import HOST, h
from oidc_issuer import TestIssuer, issuer_config
from psycopg import sql
from test_lookups import GROUPS, USERS, FakeDirectory, ldap_cfg

pytestmark = pytest.mark.db


@pytest.fixture
def idp() -> TestIssuer:
    return TestIssuer()


@pytest.fixture
def ldap() -> FakeDirectory:
    return FakeDirectory()


@pytest.fixture
def oidc_transport(idp: TestIssuer) -> Any:
    return idp.transport


@pytest.fixture
def ldap_connect(ldap: FakeDirectory) -> Any:
    return {"ldap:egroup": ldap.connect}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    cfg = issuer_config(groups=[ldap_cfg().model_dump()])
    return {
        "auth": {
            "providers": ["token", "oidc"],
            "issuers": {"test": cfg},
            "admins": ["root", "egroup:lep-archive"],
            "group_cache_ttl": 0,  # every request looks up again
        }
    }


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


def groups(me: dict[str, Any]) -> set[tuple[str, str]]:
    return {(g["name"], g["source"]) for g in me["groups"]}


def test_ldap_groups_for_oidc_and_personal_tokens(
    client: TestClient, idp: TestIssuer, ldap: FakeDirectory, db: Any
) -> None:
    jwt = idp.token(preferred_username="alice")
    me = client.get("/me", headers=h(jwt)).json()
    expected = {("egroup:delphi-members", "ldap:egroup"), ("egroup:lep-archive", "ldap:egroup")}
    assert groups(me) == expected
    assert me["service_admin"] is True
    pgr = client.post("/me/tokens", json={"label": "a"}, headers=h(jwt)).json()["token"]
    assert groups(client.get("/me", headers=h(pgr)).json()) == expected  # stored user name

    ldap.down = True  # the last result serves while younger than lookup_stale_max
    assert groups(client.get("/me", headers=h(pgr)).json()) == expected
    status = client.get(f"{HOST}/ready").json()["group_sources"]["ldap:egroup"]
    assert status["status"] == "failing"
    assert status["last_failure"]

    db.execute("UPDATE principal_groups SET confirmed_at = now() - interval '2 days'")
    me = client.get("/me", headers=h(pgr)).json()
    assert groups(me) == set()  # fail closed
    assert me["service_admin"] is False


def test_lookup_result_replaces_stored_groups(
    client: TestClient, idp: TestIssuer, ldap: FakeDirectory, db: Any
) -> None:
    jwt = idp.token(preferred_username="alice")
    client.get("/me", headers=h(jwt))
    lep = next(e for e in ldap.entries if e.dn == f"CN=lep-archive,{GROUPS}")
    lep.attrs["member"] = [f"CN=bob,{USERS}"]
    me = client.get("/me", headers=h(jwt)).json()
    assert groups(me) == {("egroup:delphi-members", "ldap:egroup")}
    stored = db.execute("SELECT group_name FROM principal_groups WHERE source = 'ldap:egroup'")
    assert stored.fetchall() == [("egroup:delphi-members",)]
