from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, token_for

from pg_retrieve.app import create_app
from pg_retrieve.config import Config
from pg_retrieve.telemetry import setup_telemetry

pytestmark = pytest.mark.db

COLL = "mbi/research"


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {"lexicon": {"max_bytes": 4000}}


@pytest.fixture
def admin_of_coll(client: TestClient, run_cli: Cli, root: str) -> str:
    """ann: admin of COLL, not a service admin."""
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "admin")
    return token_for(run_cli, "ann")


def test_builtins_are_registered_once(
    client: TestClient, root: str, schema: str, test_dsn: str
) -> None:
    listed = client.get("/profiles", headers=h(root)).json()["profiles"]
    assert [(p["name"], p["version"], p["scope"]) for p in listed] == [
        ("generic", 1, "service"),
        ("scientific", 1, "service"),
    ]
    # a second start on the same database adds nothing
    config = Config.model_validate({"database": {"schema": schema}})
    tel = setup_telemetry(config, {})
    with TestClient(create_app(config, conninfo=test_dsn, telemetry=tel)):
        pass
    tel.shutdown()
    again = client.get("/profiles", headers=h(root)).json()["profiles"]
    assert len(again) == 2


def test_service_lexicon_versions(client: TestClient, root: str, run_cli: Cli) -> None:
    lex = {"units": ["GeV"]}
    r = client.post("/lexicons/vocab", json=lex, headers=h(root))
    assert r.status_code == 201
    assert (r.json()["version"], r.json()["created"]) == (1, True)
    same = client.post("/lexicons/vocab", json={"units": ["GeV"]}, headers=h(root))
    assert (same.status_code, same.json()["created"]) == (200, False)
    v2 = client.post("/lexicons/vocab", json={"units": ["GeV", "TeV"]}, headers=h(root)).json()
    assert v2["version"] == 2

    reader = token_for(run_cli, "reader")
    got = client.get("/lexicons/vocab/latest", headers=h(reader)).json()
    assert (got["version"], got["body"]) == (2, {"units": ["GeV", "TeV"]})
    assert client.get("/lexicons/vocab/1", headers=h(reader)).json()["body"] == lex
    assert client.get("/lexicons/vocab/9", headers=h(reader)).status_code == 404
    assert client.post("/lexicons/vocab", json=lex, headers=h(reader)).status_code == 403


def test_upload_checks(client: TestClient, root: str) -> None:
    def post(name: str, **kw: Any) -> Any:
        return client.post(f"/lexicons/{name}", headers=h(root), **kw)

    assert post("check", json={}).status_code == 422
    assert post("Bad_Name", json={}).status_code == 422
    assert post("x", content=b"not json").status_code == 422
    assert post("x", json=[1]).status_code == 422
    assert post("x", json={"units": ["u" * 5000]}).status_code == 413
    r = post("x", json={"colours": []})
    assert r.json()["detail"]["problems"] == ["unknown section 'colours'"]


def test_collection_lexicons(
    client: TestClient, admin_of_coll: str, run_cli: Cli, root: str
) -> None:
    url = f"/collections/{COLL}/lexicons"
    regex = {"aliases": {"x": ["/a+/"]}}
    r = client.post(f"{url}/inst", json=regex, headers=h(admin_of_coll))
    assert r.status_code == 422
    assert r.json()["detail"]["problems"] == ["aliases.x: regexes only in service lexicons"]
    ok = client.post(f"{url}/inst", json={"aliases": {"x": ["a b"]}}, headers=h(admin_of_coll))
    assert ok.json()["scope"] == "collection"

    run_cli("principal", "create", "bob")
    run_cli("grant", "principal", "bob", COLL, "read")
    bob = token_for(run_cli, "bob")
    assert [e["name"] for e in client.get(url, headers=h(bob)).json()["lexicons"]] == ["inst"]
    assert client.post(f"{url}/inst", json={}, headers=h(bob)).status_code == 403
    outsider = token_for(run_cli, "eve")
    assert client.get(url, headers=h(outsider)).status_code == 404
    # service listing does not show collection lexicons
    service = client.get("/lexicons", headers=h(root)).json()["lexicons"]
    assert [e["name"] for e in service] == ["physics"]  # shipped (2.6)


def test_collection_profile_selection(client: TestClient, root: str) -> None:
    r = client.post(
        "/collections", json={"name": "d", "profile": "scientific@latest"}, headers=h(root)
    )
    assert r.json()["profile"] == "scientific@1"
    assert client.post("/collections", json={"name": "e"}, headers=h(root)).json()["profile"] == (
        "generic@1"
    )
    bad = client.post("/collections", json={"name": "f", "profile": "nope@1"}, headers=h(root))
    assert bad.status_code == 422


def test_profile_in_use_cannot_be_deleted(client: TestClient, root: str) -> None:
    make_collection(client, root, "d")
    r = client.delete("/profiles/generic/1", headers=h(root))
    assert r.status_code == 409
    assert r.json()["detail"]["used_by"] == ["d"]
    client.post("/profiles/spare", json={"fields": {}}, headers=h(root))
    assert client.delete("/profiles/spare/1", headers=h(root)).status_code == 204


def put(client: TestClient, token: str, doc_id: str, text: str, **kw: Any) -> Any:
    url = f"/collections/{COLL}/documents/{doc_id}"
    return client.put(url, json={"text": text, **kw}, headers=h(token))


def test_profile_change_rederives(client: TestClient, admin_of_coll: str) -> None:
    tok = admin_of_coll
    assert put(client, tok, "a", "---\nyear: 2001\ngroup: cms\n---\n# A\n", aliases=["x:1"])
    assert put(client, tok, "b", "---\nyear: 2002\ngroup: cms\n---\n# B\n")
    base = f"/collections/{COLL}"

    clash = {"aliases": {"group": {"from": "group"}}}
    client.post(f"{base}/profiles/inst", json=clash, headers=h(tok))
    r = client.patch(base, json={"profile": "inst@1"}, headers=h(tok))
    assert r.status_code == 200, r.text
    assert r.json()["warnings"] == ["b: alias group:cms is held by a; stored without it"]
    assert client.get(f"{base}/documents/a", headers=h(tok)).json()["aliases"] == [
        "group:cms",
        "x:1",
    ]

    good = {"fields": {"year": {"type": "int"}, "group": {"type": "keyword"}}}
    client.post(f"{base}/profiles/inst", json=good, headers=h(tok))
    r = client.patch(base, json={"profile": "inst@latest", "description": "papers"}, headers=h(tok))
    assert r.status_code == 200
    assert r.json()["warnings"] == []
    assert (r.json()["profile"], r.json()["description"]) == ("inst@2", "papers")
    doc = client.get(f"{base}/documents/a", headers=h(tok)).json()
    assert doc["fields"] == {"year": 2001, "group": "cms"}
    assert doc["aliases"] == ["x:1"]  # the payload's alias survives


def test_profile_change_with_alias_conflicts(client: TestClient, admin_of_coll: str) -> None:
    tok, base = admin_of_coll, f"/collections/{COLL}"

    def profile(name: str, body: dict[str, Any]) -> Any:
        client.post(f"{base}/profiles/{name}", json=body, headers=h(tok))
        return client.patch(base, json={"profile": f"{name}@latest"}, headers=h(tok))

    def aliases(doc_id: str) -> list[str]:
        doc = client.get(f"{base}/documents/{doc_id}", headers=h(tok)).json()
        return list(doc["aliases"])

    assert profile("one", {"aliases": {"g": {"from": "g"}}}).status_code == 200
    put(client, tok, "c", "---\ng: X\n---\n# C\n")
    put(client, tok, "a", "---\ng: X\nk: 1\n---\n# A\n")
    put(client, tok, "b", "---\nk: 1\n---\n# B\n", aliases=["k:1"])
    both = {"aliases": {"g": {"from": "g", "normalise": ["lower"]}, "k": {"from": "k"}}}
    r = profile("two", both)
    # nobody holds g:x yet, so the first gets it; k:1 stays with the one that was given it
    assert r.json()["warnings"] == [
        "c: alias g:x is held by a; stored without it",
        "a: alias k:1 is held by b; stored without it",
    ]
    assert (aliases("a"), aliases("b"), aliases("c")) == (["g:x"], ["k:1"], [])
    # who holds an alias already keeps it, whatever its place in the order
    assert client.delete(f"{base}/documents/a", headers=h(tok)).status_code == 204
    put(client, tok, "a", "---\ng: X\n---\n# A\n")
    assert profile("two", {**both, "fields": {"k": {"type": "int"}}}).json()["warnings"] == [
        "a: alias g:x is held by c; stored without it"
    ]
    # two documents given what becomes one alias: refused, and nothing changes
    put(client, tok, "d", "# D\n", aliases=["q:Y"])
    put(client, tok, "e", "# E\n", aliases=["q:y"])
    r = profile("two", {"aliases": {"q": {"from": "q", "normalise": ["lower"]}}})
    assert r.status_code == 422
    assert r.json()["detail"]["problems"] == ["alias q:y would be held by d and e"]
    assert (aliases("c"), aliases("d"), aliases("e")) == (["g:x"], ["q:Y"], ["q:y"])


def test_collection_profile_wins_over_service(client: TestClient, admin_of_coll: str) -> None:
    base = f"/collections/{COLL}"
    own = {"fields": {"note": {"type": "text"}}}
    client.post(f"{base}/profiles/scientific", json=own, headers=h(admin_of_coll))
    r = client.patch(base, json={"profile": "scientific@latest"}, headers=h(admin_of_coll))
    got = client.get(f"{base}/profiles/scientific/latest", headers=h(admin_of_coll)).json()
    assert got["scope"] == "collection"
    assert r.json()["profile"] == "scientific@1"
