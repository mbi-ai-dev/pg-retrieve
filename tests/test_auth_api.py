from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import HOST, Cli, h, make_collection, token_for
from psycopg import sql

pytestmark = pytest.mark.db


# authentication ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/me", "/collections", "/info"])
def test_no_token_is_401(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert r.json()["error"] == "unauthenticated"


def test_probes_need_no_token(client: TestClient) -> None:
    assert client.get(f"{HOST}/health").status_code == 200
    assert client.get(f"{HOST}/ready").status_code == 200


def test_unknown_or_malformed_token_is_401(client: TestClient) -> None:
    assert client.get("/me", headers=h("pgr_" + "A" * 43)).status_code == 401
    assert client.get("/me", headers=h("nonsense")).status_code == 401
    assert client.get("/me", headers={"Authorization": "Basic abc"}).status_code == 401


def test_me(client: TestClient, root: str) -> None:
    body = client.get("/me", headers=h(root)).json()
    assert body["subject"] == "root"
    assert body["service_admin"] is True
    assert body["token"]["label"] == "test"


def test_expired_disabled_and_revoked(
    client: TestClient, run_cli: Cli, conn: psycopg.Connection, schema: str
) -> None:
    ann = token_for(run_cli, "ann")
    assert client.get("/me", headers=h(ann)).status_code == 200
    run_cli("principal", "disable", "ann")
    assert client.get("/me", headers=h(ann)).status_code == 401
    run_cli("principal", "enable", "ann")
    assert client.get("/me", headers=h(ann)).status_code == 200
    conn.execute(
        sql.SQL("UPDATE {}.tokens SET expires_at = now() - interval '1 s'").format(
            sql.Identifier(schema)
        )
    )
    assert client.get("/me", headers=h(ann)).status_code == 401


def test_token_lifecycle_over_http(client: TestClient, run_cli: Cli) -> None:
    ann = token_for(run_cli, "ann")
    r = client.post("/me/tokens", json={"label": "agent", "role_ceiling": "read"}, headers=h(ann))
    assert r.status_code == 201
    new = r.json()
    assert new["token"].startswith("pgr_")
    assert client.get("/me", headers=h(new["token"])).json()["token"]["role_ceiling"] == "read"
    listed = client.get("/me/tokens", headers=h(ann)).json()["tokens"]
    assert {t["label"] for t in listed} == {"test", "agent"}
    assert "hash" not in listed[0]
    assert client.delete(f"/me/tokens/{new['id']}", headers=h(ann)).status_code == 204
    assert client.get("/me", headers=h(new["token"])).status_code == 401


def test_operators_list_and_revoke_tokens(
    client: TestClient, run_cli: Cli,
    conn: psycopg.Connection, schema: str,
) -> None:  # fmt: skip
    ann = token_for(run_cli, "ann", "--ceiling", "read", "--pattern", "x/*")
    bob = token_for(run_cli, "bob")

    def table(*args: str) -> dict[str, list[str]]:
        head, *rows = [line.split("\t") for line in run_cli("token", "list", *args).splitlines()]
        assert head[:4] == ["id", "state", "principal", "label"]
        assert all(len(row) == len(head) for row in rows)
        return {row[2]: row for row in rows}

    both = table()
    assert both["ann"][1:6] == ["active", "ann", "test", "read", "x/*"]
    assert both["bob"][4:6] == ["-", "-"]
    assert ann not in run_cli("token", "list")
    assert set(table("bob")) == {"bob"}

    assert run_cli("token", "revoke", both["ann"][0]) == f"token {both['ann'][0]} of ann revoked"
    assert client.get("/me", headers=h(ann)).status_code == 401
    assert client.get("/me", headers=h(bob)).status_code == 200
    assert table()["ann"][1] == "revoked"
    for token_id in (both["ann"][0], "999999"):  # again, or unknown: an error, not silence
        with pytest.raises(AssertionError, match="no token"):
            run_cli("token", "revoke", token_id)
    audit = conn.execute(
        sql.SQL("SELECT object_id FROM {}.audit WHERE action = 'token.revoke'").format(
            sql.Identifier(schema)
        )
    ).fetchall()
    assert audit == [(both["ann"][0],)]

    run_cli("principal", "disable", "bob")
    assert table()["bob"][1] == "disabled"


def test_restricted_token_cannot_mint_tokens(client: TestClient, run_cli: Cli) -> None:
    agent = token_for(run_cli, "ann", "--ceiling", "read")
    r = client.post("/me/tokens", json={"label": "escalate"}, headers=h(agent))
    assert r.status_code == 403
    assert client.get("/me/tokens", headers=h(agent)).status_code == 403


def test_token_expiry_is_bounded(client: TestClient, run_cli: Cli) -> None:
    ann = token_for(run_cli, "ann")
    r = client.post("/me/tokens", json={"label": "x", "expires_in_days": 400}, headers=h(ann))
    assert r.status_code == 422


# the full_text property (1.13) ---------------------------------------------------------------


def test_full_text_token_from_the_cli(client: TestClient, run_cli: Cli, root: str) -> None:
    make_collection(client, root, "delphi/notes")
    agent = token_for(run_cli, "agent", "--full-text")
    me = client.get("/me", headers=h(agent)).json()
    assert me["token"]["full_text"] is True
    assert me["collections"] == []  # it adds no collection
    (listed,) = client.get("/me/tokens", headers=h(agent)).json()["tokens"]
    assert listed["full_text"] is True


def test_full_text_token_over_http_needs_a_service_admin(
    client: TestClient, run_cli: Cli, root: str, conn: psycopg.Connection, schema: str
) -> None:
    body = {"label": "agent", "full_text": True}
    ann = token_for(run_cli, "ann")
    holder = token_for(run_cli, "ann", "--full-text")  # carrying it is not enough to pass it on
    scoped = token_for(run_cli, "root", "--pattern", "delphi/*")
    for token in (ann, holder, scoped):
        r = client.post("/me/tokens", json=body, headers=h(token))
        assert r.status_code == 403, r.text

    r = client.post("/me/tokens", json={**body, "role_ceiling": "read"}, headers=h(root))
    assert r.status_code == 201
    assert r.json()["full_text"] is True
    me = client.get("/me", headers=h(r.json()["token"])).json()
    assert me["token"]["full_text"] is True
    assert me["service_admin"] is False

    rows = conn.execute(
        sql.SQL(
            "SELECT outcome, detail FROM {}.audit"
            " WHERE action = 'token.create' AND principal_id IS NOT NULL ORDER BY id"
        ).format(sql.Identifier(schema))
    ).fetchall()
    assert rows == [("denied", None), ("denied", None), ("ok", {"full_text": True})]


def test_other_tokens_do_not_mention_full_text(client: TestClient, run_cli: Cli) -> None:
    ann = token_for(run_cli, "ann")
    r = client.post("/me/tokens", json={"label": "plain"}, headers=h(ann))
    assert "full_text" not in r.json()
    assert "full_text" not in client.get("/me", headers=h(ann)).json()["token"]
    tokens = client.get("/me/tokens", headers=h(ann)).json()["tokens"]
    assert len(tokens) == 2
    assert all("full_text" not in t for t in tokens)


# collections and visibility ---------------------------------------------------------------


def test_only_service_admins_create_collections(
    client: TestClient, run_cli: Cli, root: str, conn: psycopg.Connection, schema: str
) -> None:
    ann = token_for(run_cli, "ann")
    r = client.post("/collections", json={"name": "delphi/notes"}, headers=h(ann))
    assert r.status_code == 403
    make_collection(client, root, "delphi/notes")
    again = client.post("/collections", json={"name": "delphi/notes"}, headers=h(root))
    assert again.status_code == 409
    outcomes = conn.execute(
        sql.SQL("SELECT action, outcome FROM {}.audit WHERE action = 'collection.create'").format(
            sql.Identifier(schema)
        )
    ).fetchall()
    assert sorted(outcomes) == [("collection.create", "denied"), ("collection.create", "ok")]


def test_reserved_and_bad_names(client: TestClient, root: str) -> None:
    for name in ["delphi/grants", "/x", "a b"]:
        r = client.post("/collections", json={"name": name}, headers=h(root))
        assert r.status_code == 422, name
        assert r.json()["error"] == "invalid"


def test_invisible_is_404_and_visible_follows_grants(
    client: TestClient, run_cli: Cli, root: str
) -> None:
    make_collection(client, root, "delphi/notes")
    make_collection(client, root, "mbi/research")
    ann = token_for(run_cli, "ann")
    assert client.get("/collections", headers=h(ann)).json()["collections"] == []
    assert client.get("/collections/delphi/notes", headers=h(ann)).status_code == 404
    assert client.get("/collections/nope", headers=h(ann)).status_code == 404

    r = client.post(
        "/collections/delphi/notes/grants",
        json={"subject_kind": "principal", "subject": "ann", "role": "read"},
        headers=h(root),
    )
    assert r.status_code == 201
    names = [c["name"] for c in client.get("/collections", headers=h(ann)).json()["collections"]]
    assert names == ["delphi/notes"]
    assert client.get("/collections/delphi/notes", headers=h(ann)).json()["role"] == "read"
    # readable but not admin: 403, not 404
    assert client.get("/collections/delphi/notes/grants", headers=h(ann)).status_code == 403
    assert client.delete("/collections/delphi/notes", headers=h(ann)).status_code == 403


def test_prefix_grants_and_groups(client: TestClient, run_cli: Cli, root: str) -> None:
    for name in ["delphi", "delphi/notes", "delphi/theses"]:
        make_collection(client, root, name)
    bob = token_for(run_cli, "bob")
    run_cli("group", "add", "delphi-members", "bob")
    r = client.post(
        "/grants",
        json={
            "subject_kind": "group",
            "subject": "local:delphi-members",
            "collection_pattern": "delphi/*",
            "role": "write",
        },
        headers=h(root),
    )
    assert r.status_code == 201
    visible = {
        c["name"]: c["role"]
        for c in client.get("/collections", headers=h(bob)).json()["collections"]
    }
    assert visible == {"delphi/notes": "write", "delphi/theses": "write"}
    listed = client.get("/collections/delphi/notes/grants", headers=h(root)).json()["grants"]
    assert [g["inherited"] for g in listed] == [True]
    # an inherited grant cannot be removed through the collection
    gid = listed[0]["id"]
    assert (
        client.delete(f"/collections/delphi/notes/grants/{gid}", headers=h(root)).status_code == 404
    )
    assert client.delete(f"/grants/{gid}", headers=h(root)).status_code == 204
    assert client.get("/collections", headers=h(bob)).json()["collections"] == []


def test_admin_through_a_group(client: TestClient, run_cli: Cli) -> None:
    carol = token_for(run_cli, "carol")
    assert client.get("/me", headers=h(carol)).json()["service_admin"] is False
    run_cli("group", "add", "ops", "carol")
    me = client.get("/me", headers=h(carol)).json()
    assert me["service_admin"] is True
    assert {"name": "local:ops", "source": "static", "confirmed_at": None} in me["groups"]


def test_restricted_admin_token_is_not_service_admin(
    client: TestClient, run_cli: Cli, root: str
) -> None:
    make_collection(client, root, "delphi/notes")
    make_collection(client, root, "mbi/research")
    scoped = token_for(run_cli, "root", "--pattern", "delphi/*")
    assert client.get("/me", headers=h(scoped)).json()["service_admin"] is False
    assert client.get("/collections", headers=h(scoped)).json()["collections"] == []
    assert client.post("/collections", json={"name": "x"}, headers=h(scoped)).status_code == 403


def test_delete_collection(client: TestClient, root: str) -> None:
    make_collection(client, root, "tmp")
    assert client.delete("/collections/tmp", headers=h(root)).status_code == 204
    assert client.get("/collections/tmp", headers=h(root)).status_code == 404


def test_error_body_shape(client: TestClient, root: str) -> None:
    body: dict[str, Any] = client.get("/collections/none", headers=h(root)).json()
    assert set(body) == {"error", "message", "detail"}
    assert body["error"] == "not_found"


def test_cli_lists_grants(run_cli: Cli) -> None:
    run_cli("principal", "create", "dave")
    gid = run_cli("grant", "principal", "dave", "mbi/*", "read").split()[-1]
    assert run_cli("grants") == f"{gid}\tprincipal\tdave\tmbi/*\tread"
    run_cli("revoke", gid)
    assert run_cli("grants") == ""
