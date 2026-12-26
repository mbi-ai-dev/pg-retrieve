"""What the index keeps in step with the document and the chunker (docs/spec.md 10.2, 10.3)."""

from __future__ import annotations

from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import API, h, rebuild
from test_indexes_api import (  # noqa: F401
    BASE,
    COLL,
    SMALL,
    TEXT,
    FakeEmbedder,
    chunks,
    config_overrides,
    db,
    drain,
    embedders,
    fake,
    put,
    state,
    writer,
)
from test_rebuild import Interrupted, filled, search, vector_count  # noqa: F401

from pg_retrieve.client import content_hash
from pg_retrieve.embedding import EmbeddingError, PermanentEmbeddingError
from pg_retrieve.indexes import queue

pytestmark = pytest.mark.db

PART_2 = TEXT.index("## Part 2")


def pages_of(db: psycopg.Connection, doc_id: str) -> list[tuple[Any, Any]]:  # noqa: F811
    return [(r["page_start"], r["page_end"]) for r in chunks(db, doc_id)]


# pages and title (10.2) ---------------------------------------------------------------------


@pytest.mark.parametrize("fill", ["server", "none"])
def test_a_new_pages_map_reaches_the_chunks(
    client: TestClient, filled: str, db: psycopg.Connection, fake: FakeEmbedder, fill: str  # noqa: F811
) -> None:  # fmt: skip
    ids = [r["chunk_id"] for r in chunks(db, "rb")]
    n_vectors = vector_count(db)
    fake.inputs.clear()
    assert set(pages_of(db, "rb")) == {(None, None)}

    pages = [{"page": 5, "start": 0}, {"page": 6, "start": PART_2}]
    assert put(client, filled, "rb", pages=pages, fill=fill)["state"] == "ready"
    first, *_, last = pages_of(db, "rb")
    assert (first[0], last[1]) == (5, 6)
    hit = client.post(
        "/search", json={"query": "measured value", "mode": "lex"}, headers=h(filled)
    ).json()["hits"][0]
    assert hit["pages"] is not None

    pages[0]["page"], pages[1]["page"] = 7, 8  # a corrected map
    put(client, filled, "rb", pages=pages, fill=fill)
    first, *_, last = pages_of(db, "rb")
    assert (first[0], last[1]) == (7, 8)
    put(client, filled, "rb", fill=fill)  # and none again
    assert set(pages_of(db, "rb")) == {(None, None)}

    assert [r["chunk_id"] for r in chunks(db, "rb")] == ids
    assert vector_count(db) == n_vectors
    assert fake.inputs == []


def test_sending_a_document_again_repairs_its_pages(
    client: TestClient, writer: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    pages = [{"page": 5, "start": 0}, {"page": 6, "start": PART_2}]
    put(client, writer, "rb", pages=pages)
    right = pages_of(db, "rb")
    db.execute("UPDATE chunks SET page_start = NULL, page_end = NULL")  # as before the fix
    assert put(client, writer, "rb", pages=pages)["changed"] is False
    assert pages_of(db, "rb") == right


@pytest.mark.parametrize("fill", ["server", "none"])
def test_a_new_title_reaches_the_lexical_data(
    client: TestClient, writer: str, db: psycopg.Connection, fill: str  # noqa: F811
) -> None:  # fmt: skip
    put(client, writer, "small", SMALL, metadata={"title": "Tau polarisation"})
    assert search(client, writer, "polarisation", "lex") == ["small"]
    put(client, writer, "small", SMALL, metadata={"title": "Charm lifetimes"}, fill=fill)
    assert search(client, writer, "lifetimes", "lex") == ["small"]
    assert search(client, writer, "polarisation", "lex") == []
    assert search(client, writer, "quarks", "lex") == ["small"]
    assert state(db, "small")["state"] == "ready"


# the chunker version (10.2) -----------------------------------------------------------------


def test_an_outdated_index_takes_no_new_chunks(
    client: TestClient, writer: str, root: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    put(client, writer, "small", SMALL)
    running = client.get(f"{BASE}/index", headers=h(writer)).json()["chunker_version"]
    db.execute("UPDATE indexes SET chunker_version = 'markdown/0/00000000'")  # before an upgrade

    def send(doc_id: str, text: str, **body: Any) -> Any:
        url = f"{BASE}/documents/{doc_id}"
        return client.put(url, json={"text": text, **body}, headers=h(writer))

    for doc_id in ("new", "small"):
        r = send(doc_id, TEXT)
        assert (r.status_code, r.json()["error"]) == (409, "chunker_mismatch"), r.text
        assert "rebuild" in r.json()["message"]
    assert client.get(f"{BASE}/documents/new", headers=h(writer)).status_code == 404
    assert {r["doc_version"] for r in chunks(db, "small")} == {content_hash(SMALL)}
    assert send("small", SMALL, metadata={"year": 1991}).status_code == 200  # nothing to cut
    assert send("later", TEXT, fill="none").json()["state"] == "pending"

    assert rebuild(client, root, COLL)["chunker_version"] == running
    drain(client)
    assert state(db, "later")["state"] == state(db, "small")["state"] == "ready"
    assert send("new", TEXT).json()["state"] == "ready"


def test_the_queue_does_not_chunk_for_an_outdated_index(
    client: TestClient, writer: str, root: str, db: psycopg.Connection  # noqa: F811
) -> None:  # fmt: skip
    put(client, writer, "rb")
    rebuild(client, root, COLL, chunker_options={"target_chars": 1000, "max_chars": 1500})
    db.execute("UPDATE indexes SET chunker_version = 'markdown/0/00000000'")
    drain(client)
    assert chunks(db, "rb") == []
    assert "rebuild the index" in state(db, "rb")["error"]
    rebuild(client, root, COLL)  # clears the failure
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["attempts"], st["error"]) == ("ready", 0, None)


# failures of an older version (10.3) --------------------------------------------------------


@pytest.mark.parametrize("error", [PermanentEmbeddingError("bad"), EmbeddingError("down")])
@pytest.mark.parametrize("fake", [Interrupted()])
def test_a_failure_does_not_count_for_a_newer_version(
    client: TestClient,
    writer: str,  # noqa: F811
    root: str,
    db: psycopg.Connection,  # noqa: F811
    fake: Interrupted,  # noqa: F811
    error: Exception,
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "rb")
    new = TEXT + "\nA later remark.\n"

    async def write() -> None:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url=API) as c:
            r = await c.put(f"{BASE}/documents/rb", json={"text": new}, headers=h(writer))
            assert r.status_code == 200, r.text

    fake.during, fake.then = write, error
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    assert client.portal.call(queue.work_once, svc.pool, svc.config, svc.embedders)
    st = state(db, "rb")
    assert (st["state"], st["queued"], st["attempts"], st["error"]) == ("lexical", True, 0, None)
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["version"]) == ("ready", content_hash(new))
