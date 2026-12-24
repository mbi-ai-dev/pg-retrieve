"""OIDC sign-in, groups and errors through the HTTP API and MCP (docs/spec.md 1.12)."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import HOST, h
from oidc_issuer import TestIssuer, issuer_config
from psycopg import sql

pytestmark = pytest.mark.db


@pytest.fixture
def idp() -> TestIssuer:
    return TestIssuer()


@pytest.fixture
def oidc_transport(idp: TestIssuer) -> Any:
    return idp.transport


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {
        "auth": {
            "providers": ["token", "oidc"],
            "issuers": {"test": issuer_config()},
            "admins": ["root", "sso:ops"],
        }
    }


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


def test_sign_in_records_the_principal(client: TestClient, idp: TestIssuer, db: Any) -> None:
    me = client.get("/me", headers=h(idp.token()))
    assert me.status_code == 200, me.text
    body = me.json()
    assert body["subject"] == "test:alice-sub"
    assert body["display_name"] == "Alice Example"
    assert body["service_admin"] is True  # through the claim group sso:ops
    assert body["token"] == {"id": None, "label": "oidc:test", "role_ceiling": None,
                             "collection_pattern": None}  # fmt: skip
    names = {(g["name"], g["source"]) for g in body["groups"]}
    assert names == {("sso:delphi", "claim:groups"), ("sso:ops", "claim:groups")}
    row = db.execute(
        "SELECT issuer, username, email, signed_in_at IS NOT NULL FROM principals"
        " WHERE subject = 'test:alice-sub'"
    ).fetchone()
    assert row == ("test", "alice", "alice@example.org", True)


def test_absent_claims_keep_stored_values(client: TestClient, idp: TestIssuer, db: Any) -> None:
    client.get("/me", headers=h(idp.token()))
    r = client.get("/me", headers=h(idp.token(name=None, email=None, jti="2", groups=["x"])))
    assert r.json()["display_name"] == "Alice Example"
    stored = db.execute(
        "SELECT group_name FROM principal_groups pg JOIN principals p ON p.id = pg.principal_id"
        " WHERE p.subject = 'test:alice-sub'"
    ).fetchall()
    assert stored == [("sso:x",)]  # claim groups replaced at the new sign-in


def test_personal_token_carries_claim_groups_for_a_while(
    client: TestClient, idp: TestIssuer, db: Any
) -> None:
    r = client.post("/me/tokens", json={"label": "agent"}, headers=h(idp.token()))
    assert r.status_code == 201, r.text
    pgr = r.json()["token"]
    me = client.get("/me", headers=h(pgr)).json()
    assert me["subject"] == "test:alice-sub"
    assert me["service_admin"] is True
    assert {g["name"] for g in me["groups"]} == {"sso:delphi", "sso:ops"}
    assert all(g["confirmed_at"] for g in me["groups"])
    db.execute(
        "UPDATE principals SET signed_in_at = now() - interval '8 days'"
        " WHERE subject = 'test:alice-sub'"
    )
    me = client.get("/me", headers=h(pgr)).json()
    assert me["groups"] == []
    assert me["service_admin"] is False


def test_disabled_principal_is_refused(client: TestClient, idp: TestIssuer, db: Any) -> None:
    token = idp.token()
    assert client.get("/me", headers=h(token)).status_code == 200
    db.execute("UPDATE principals SET disabled = true WHERE subject = 'test:alice-sub'")
    assert client.get("/me", headers=h(token)).status_code == 401  # remembered, still checked
    assert client.get("/me", headers=h(idp.token(jti="new"))).status_code == 401


def test_deleted_principal_is_recorded_again(client: TestClient, idp: TestIssuer, db: Any) -> None:
    token = idp.token()
    assert client.get("/me", headers=h(token)).status_code == 200
    db.execute("DELETE FROM principals WHERE subject = 'test:alice-sub'")
    assert client.get("/me", headers=h(token)).status_code == 200


def test_invalid_token_is_401_with_invalid_token(client: TestClient, idp: TestIssuer) -> None:
    for token in (idp.token(aud="other"), "a.b.c", "pgr_" + "x" * 43):
        r = client.get("/me", headers=h(token))
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == 'Bearer error="invalid_token"'


def test_unreachable_issuer_is_503(client: TestClient, idp: TestIssuer) -> None:
    idp.down = True
    svc = client.app.state.service  # type: ignore[attr-defined]
    for issuer in svc.verifier.issuers.values():
        issuer.loaded = False
        issuer.last_fetch = -1e9
    r = client.get("/me", headers=h(idp.token()))
    assert r.status_code == 503
    assert r.headers["retry-after"] == "60"
    assert r.json()["error"] == "issuer_unavailable"
    ready = client.get(f"{HOST}/ready").json()
    assert ready["issuers"] == {"test": "unavailable"}


def test_mcp_accepts_oidc_tokens(client: TestClient, idp: TestIssuer) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    headers = {**h(idp.token()), "Accept": "application/json, text/event-stream"}
    r = client.post(f"{HOST}/mcp", json=body, headers=headers)
    assert r.status_code == 200, r.text
    r = client.post(f"{HOST}/mcp", json=body, headers={**headers, **h("a.b.c")})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == 'Bearer error="invalid_token"'
