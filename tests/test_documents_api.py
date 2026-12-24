from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from random import Random
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, token_for

from pg_retrieve.client import content_hash, payload_hash

pytestmark = pytest.mark.db

COLL = "delphi/notes"
URL = f"/collections/{COLL}/documents"
TEXT = "---\ntitle: R_b at LEP\ntags: [electroweak]\n---\n# R_b\n\nBody text.\n"


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {"ingest": {"max_chars": 5000}}


@pytest.fixture
def writer(client: TestClient, run_cli: Cli, root: str) -> str:
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    return token_for(run_cli, "ann")


def put(client: TestClient, token: str, doc_id: str, **body: Any) -> Any:
    body.setdefault("text", TEXT)
    return client.put(f"{URL}/{doc_id}", json=body, headers=h(token))


def test_put_get_and_hashes(client: TestClient, writer: str) -> None:
    r = put(client, writer, "note-1", metadata={"card": {"x": 1}}, source={"pdf": "a.pdf"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["created"]
    assert body["changed"]
    assert body["version"] == content_hash(TEXT)
    assert body["metadata_hash"] == payload_hash({"card": {"x": 1}}, None, None, {"pdf": "a.pdf"})

    doc = client.get(f"{URL}/note-1", headers=h(writer)).json()
    assert doc["title"] == "R_b at LEP"
    assert doc["fields"] == {"title": "R_b at LEP", "tags": ["electroweak"]}
    assert doc["metadata"]["card"] == {"x": 1}
    assert doc["n_lines"] == 7
    assert doc["origin"] == "api"
    assert doc["text"] == TEXT


def test_unchanged_and_metadata_only(client: TestClient, writer: str) -> None:
    first = put(client, writer, "n").json()
    again = put(client, writer, "n").json()
    assert again["changed"] is False
    meta = put(client, writer, "n", metadata={"citations": 3}).json()
    assert meta["changed"] is True
    assert meta["version"] == first["version"]
    assert meta["metadata_hash"] != first["metadata_hash"]


def test_line_endings_do_not_change_the_version(client: TestClient, writer: str) -> None:
    v1 = put(client, writer, "n").json()["version"]
    v2 = put(client, writer, "n", text=TEXT.replace("\n", "\r\n")).json()
    assert v2["version"] == v1
    assert v2["changed"] is False


def test_conditional_put(client: TestClient, writer: str) -> None:
    v1 = put(client, writer, "n").json()["version"]
    r = put(client, writer, "n", text=TEXT + "more\n", if_version="0" * 64)
    assert r.status_code == 409
    assert r.json()["detail"]["version"] == v1
    assert put(client, writer, "n", text=TEXT + "more\n", if_version=v1).status_code == 200
    new = put(client, writer, "new", if_version="0" * 64)
    assert new.status_code == 409
    assert new.json()["detail"]["version"] is None


def test_rights(client: TestClient, writer: str, run_cli: Cli) -> None:
    run_cli("principal", "create", "bob")
    run_cli("grant", "principal", "bob", COLL, "read")
    bob = token_for(run_cli, "bob")
    carol = token_for(run_cli, "carol")
    put(client, writer, "n")
    assert put(client, bob, "n2").status_code == 403
    assert client.get(f"{URL}/n", headers=h(bob)).status_code == 200
    assert put(client, carol, "n2").status_code == 404
    assert client.get(f"{URL}/n", headers=h(carol)).status_code == 404


def test_invalid_input(client: TestClient, writer: str) -> None:
    assert put(client, writer, "bad id").status_code == 422
    assert put(client, writer, "x", text="a" * 6000).status_code == 413
    pages = [{"page": 1, "start": 0}, {"page": 2, "start": 0}]
    r = put(client, writer, "x", pages=pages)
    assert r.status_code == 422
    assert "ascend" in r.json()["detail"]["problems"][0]
    r = put(client, writer, "x", text="---\ndate: not a date\n---\nbody\n")
    assert r.status_code == 422
    assert "date" in r.json()["detail"]["problems"][0]


def test_bad_frontmatter_is_stored_with_a_warning(client: TestClient, writer: str) -> None:
    r = put(client, writer, "x", text="---\ntitle: [oops\n---\n# T\n")
    assert r.status_code == 200
    assert "does not parse" in r.json()["warnings"][0]
    assert client.get(f"{URL}/x", headers=h(writer)).json()["title"] == "T"


def test_pages(client: TestClient, writer: str) -> None:
    pages = [{"page": 1, "start": 0}, {"page": 2, "start": 40}]
    assert put(client, writer, "x", pages=pages).status_code == 200
    doc = client.get(f"{URL}/x", headers=h(writer)).json()
    assert (doc["pages"], doc["n_pages"]) == (pages, 2)


def test_pages_with_unknown_stretches(client: TestClient, writer: str) -> None:
    """`"page": null` marks text on a page the client could not place (9.2, 10.2)."""
    pages = [{"page": 1, "start": 0}, {"page": None, "start": 20}, {"page": 3, "start": 40}]
    assert put(client, writer, "x", pages=pages).status_code == 200
    doc = client.get(f"{URL}/x", headers=h(writer)).json()
    assert (doc["pages"], doc["n_pages"]) == (pages, 3)
    bad = {
        "follow another": [{"page": None, "start": 0}, {"page": None, "start": 5}],
        "known pages must ascend": [{"page": 2, "start": 0}, {"page": 2, "start": 5}],
        "from 1 or null": [{"page": 0, "start": 0}],
    }
    for message, entries in bad.items():
        r = put(client, writer, "y", pages=entries)
        assert r.status_code == 422, message
        assert message in r.json()["detail"]["problems"][0]


def test_aliases_and_conflicts(client: TestClient, writer: str, root: str) -> None:
    r = client.patch(f"/collections/{COLL}", json={"profile": "scientific@latest"}, headers=h(root))
    assert r.json()["profile"] == "scientific@1"

    text = "---\ndoi: https://doi.org/10.1/ABC\nyear: 1996\n---\n# A\n"
    assert put(client, writer, "a", text=text, aliases=["inspire:42"]).status_code == 200
    doc = client.get(f"{URL}/doi:10.1/abc", headers=h(writer)).json()
    assert doc["doc_id"] == "a"
    assert doc["aliases"] == ["doi:10.1/abc", "inspire:42"]
    assert doc["fields"]["year"] == 1996

    r = put(client, writer, "b", text="# B\n", aliases=["DOI:x", "doi:10.1/ABC"])
    assert r.status_code == 422
    assert r.json()["detail"]["problems"] == ["alias doi:10.1/abc is held by a"]
    # rewriting the holder itself is no conflict
    assert put(client, writer, "a", text=text + "more\n", aliases=["inspire:42"]).status_code == 200


def with_doi(title: str) -> str:
    return f"---\ndoi: 10.1/x\n---\n# {title}\n"


@pytest.fixture
def shared(client: TestClient, writer: str, root: str) -> str:
    """`m` holds doi:10.1/x; `b` and `a` derive it too and were stored without it."""
    client.patch(f"/collections/{COLL}", json={"profile": "scientific@latest"}, headers=h(root))
    assert put(client, writer, "m", text=with_doi("M")).json()["warnings"] == []
    for doc_id in ("b", "a"):
        r = put(client, writer, doc_id, text=with_doi(doc_id.upper()))
        assert r.status_code == 200, r.text
        assert r.json()["warnings"] == ["alias doi:10.1/x is held by m; stored without it"]
    return writer


def outline(client: TestClient, token: str, doc_id: str) -> tuple[list[str], list[str] | None]:
    o = client.get(f"{URL}/{doc_id}/outline", headers=h(token)).json()
    return o["aliases"], o.get("skipped_aliases")


def holder(client: TestClient, token: str) -> str:
    return str(client.get(f"{URL}/doi:10.1/x", headers=h(token)).json()["doc_id"])


DOI = ["doi:10.1/x"]


def test_a_derived_alias_held_by_another_is_left_out(client: TestClient, shared: str) -> None:
    assert outline(client, shared, "m") == (DOI, None)
    assert outline(client, shared, "b") == ([], DOI)
    # given, also when derived as well, it is a rejection, and nothing changes
    r = put(client, shared, "b", text=with_doi("B, new"), aliases=["doi:10.1/X"])
    assert r.status_code == 422
    assert r.json()["detail"]["problems"] == ["alias doi:10.1/x is held by m"]
    assert client.get(f"{URL}/b", headers=h(shared)).json()["title"] == "B"
    # a document that no longer derives it no longer waits for it
    assert put(client, shared, "a", text="# A\n").json()["warnings"] == []
    assert outline(client, shared, "a") == ([], None)
    assert client.delete(f"{URL}/m", headers=h(shared)).status_code == 204
    assert holder(client, shared) == "b"


def test_a_released_alias_goes_to_the_next_document(client: TestClient, shared: str) -> None:
    def feed() -> list[tuple[str, str]]:
        r = client.get("/changes", params={"limit": 100}, headers=h(shared)).json()
        return [(c["doc_id"], c["op"]) for c in r["changes"]]

    put(client, shared, "m", text="# M, corrected\n")
    assert holder(client, shared) == "a"  # by doc_id, not by time
    assert outline(client, shared, "a") == (DOI, None)
    assert outline(client, shared, "b") == ([], DOI)
    assert feed()[-2:] == [("a", "put"), ("m", "put")]
    # the holder writes again and keeps it; one that derives it again waits in turn
    assert put(client, shared, "a", text=with_doi("A, new")).json()["warnings"] == []
    assert put(client, shared, "m", text=with_doi("M")).json()["warnings"]
    body = {"doc_ids": ["a", "b"], "force": True}
    r = client.post(f"/collections/{COLL}/documents:delete", json=body, headers=h(shared))
    assert r.status_code == 200, r.text
    assert holder(client, shared) == "m"  # never to one deleted in the same call


def test_concurrent_writes_and_releases(client: TestClient, shared: str) -> None:
    """Whatever the order, one of the documents that derive an alias ends up holding it."""
    docs = ["m", "a", "b", "c", "d", "e"]
    headers = ["doi: 10.1/x\n", "doi: 10.1/y\n", "arxiv: '2001.00001'\ndoi: 10.1/x\n", "k: 1\n"]

    def work(n: int) -> list[int]:
        random = Random(n)
        out = []
        for i in range(25):
            doc_id = random.choice(docs)
            if random.random() < 0.25:
                r = client.delete(f"{URL}/{doc_id}", headers=h(shared))
            else:
                text = f"---\n{random.choice(headers)}---\n# {n}.{i}\n"
                r = put(client, shared, doc_id, text=text)
            out.append(r.status_code)
        return out

    with ThreadPoolExecutor(6) as pool:
        codes = {c for part in pool.map(work, range(6)) for c in part}
    assert codes <= {200, 204, 404}
    held: list[str] = []
    skipped: list[str] = []
    for doc_id in docs:
        r = client.get(f"{URL}/{doc_id}", headers=h(shared))
        if r.status_code == 404:
            continue
        has, lacks = outline(client, shared, doc_id)
        meta = r.json()["metadata"]
        derives = {f"{k}:{meta[k]}" for k in ("arxiv", "doi") if k in meta}
        assert sorted([*has, *(lacks or [])]) == sorted(derives), doc_id
        held += has
        skipped += lacks or []
    assert len(held) == len(set(held))
    assert set(skipped) <= set(held)  # none is left free while a document waits for it


def test_delete(client: TestClient, writer: str) -> None:
    v = put(client, writer, "n").json()["version"]
    assert client.delete(f"{URL}/n", headers=h(writer) | {"If-Match": '"x"'}).status_code == 409
    assert client.delete(f"{URL}/n", headers=h(writer) | {"If-Match": f'"{v}"'}).status_code == 204
    assert client.get(f"{URL}/n", headers=h(writer)).status_code == 404
    assert client.delete(f"{URL}/n", headers=h(writer)).status_code == 404


def test_prune_guard(client: TestClient, writer: str) -> None:
    for i in range(10):
        put(client, writer, f"d{i}", text=f"# {i}\n")
    url = f"/collections/{COLL}/documents:delete"
    body: dict[str, Any] = {"doc_ids": ["d0", "d1", "d2", "nope"]}
    r = client.post(url, json=body, headers=h(writer))
    assert r.status_code == 409
    assert r.json()["detail"] == {"count": 3, "total": 10}
    r = client.post(url, json=body | {"force": True}, headers=h(writer))
    assert r.json() == {"deleted": ["d0", "d1", "d2"], "missing": ["nope"]}
    assert client.post(url, json={"doc_ids": ["d3"]}, headers=h(writer)).status_code == 200


def test_diff(client: TestClient, writer: str) -> None:
    a = put(client, writer, "a").json()
    put(client, writer, "b", text="# B\n")
    manifest = [
        {"doc_id": "a", "version": a["version"], "metadata_hash": a["metadata_hash"]},
        {"doc_id": "c", "version": "v", "metadata_hash": "m"},
    ]
    url = f"/collections/{COLL}/diff"
    r = client.post(url, json={"manifest": manifest}, headers=h(writer)).json()
    assert r == {"to_upload": ["c"], "unchanged": 1}
    r = client.post(url, json={"manifest": manifest, "allow_prune": True}, headers=h(writer)).json()
    assert r["to_delete"] == ["b"]
    assert r["prune_needs_force"] is True  # 1 of 2 is more than 20 %


def test_listing_pages_through(client: TestClient, writer: str) -> None:
    for d in ["c", "a", "b"]:
        put(client, writer, d, text=f"# {d}\n")
    first = client.get(f"{URL}?fields=hash&limit=2", headers=h(writer)).json()
    assert [d["doc_id"] for d in first["documents"]] == ["a", "b"]
    rest = client.get(f"{URL}?limit=2&cursor={first['next']}", headers=h(writer)).json()
    assert [d["doc_id"] for d in rest["documents"]] == ["c"]
    assert rest["next"] is None
    assert client.get(f"{URL}?fields=text", headers=h(writer)).status_code == 422


def test_change_feed(client: TestClient, writer: str, run_cli: Cli, root: str) -> None:
    put(client, writer, "a")
    put(client, writer, "a")  # unchanged: no row
    put(client, writer, "a", metadata={"k": 1})
    client.delete(f"{URL}/a", headers=h(writer))
    make_collection(client, root, "hidden")
    client.put("/collections/hidden/documents/z", json={"text": "x"}, headers=h(root))

    feed = client.get("/changes?limit=2", headers=h(writer)).json()
    assert [(c["doc_id"], c["op"]) for c in feed["changes"]] == [("a", "put"), ("a", "put")]
    rest = client.get(f"/changes?after={feed['next']}", headers=h(writer)).json()
    assert [(c["collection"], c["op"]) for c in rest["changes"]] == [(COLL, "delete")]
    assert client.get("/changes?collection=hidden", headers=h(writer)).status_code == 404
    everything = client.get("/changes", headers=h(root)).json()["changes"]
    assert {c["collection"] for c in everything} == {COLL, "hidden"}
