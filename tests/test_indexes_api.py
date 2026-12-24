"""Indexes, server-side filling, chunk batches and the queue (docs/spec.md 3, 9.3, 10)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, token_for
from psycopg import sql

from pg_retrieve.client import content_hash, payload_hash
from pg_retrieve.config import EmbeddingModel
from pg_retrieve.embedding import EmbeddingError, InputTooLongError
from pg_retrieve.indexes import queue
from pg_retrieve.indexes.fill import chunk_id

pytestmark = pytest.mark.db

COLL = "delphi/notes"
BASE = f"/collections/{COLL}"

MODELS: dict[str, dict[str, Any]] = {
    "fake": {
        "backend": "openai",
        "endpoint": "gw",
        "model": "fake",
        "repository": "test/fake",
        "revision": "1",
        "dimension": 4,
        "max_input_tokens": 4096,
        "document_prefix": "doc: ",
        "batch_size": 2,
    },
    "worker": {
        "model": "worker",
        "repository": "test/local",
        "revision": "1",
        "dimension": 3,
        "max_input_tokens": 4096,
    },
    "wide": {
        "model": "wide",
        "repository": "test/wide",
        "revision": "1",
        "dimension": 5000,
        "max_input_tokens": 4096,
    },
    "short": {
        "model": "short",
        "repository": "test/short",
        "revision": "1",
        "dimension": 3,
        "max_input_tokens": 512,
    },
}


def section(n: int) -> str:
    return f"## Part {n}\n\n" + " ".join(["The measured value agrees with the model."] * 40)


TEXT = "---\ntitle: R_b at LEP\n---\n# R_b\n\n" + "\n\n".join(section(i) for i in range(4)) + "\n"
SMALL = "# Small\n\nOne paragraph about b quarks.\n"


class FakeEmbedder:
    def __init__(self, fail: bool = False) -> None:
        spec = EmbeddingModel.model_validate(MODELS["fake"])
        self.fingerprint = spec.fingerprint
        self.dimension = 4
        self.batch_size = 2
        self.max_input_tokens = 100_000
        self.document_prefix = "doc: "
        self.query_prefix = "query: "
        self.available = True
        self.fail = fail
        self.inputs: list[str] = []

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.fail:
            raise EmbeddingError("the endpoint is down")
        if any(len(t) > self.max_input_tokens for t in texts):  # one token per character
            raise InputTooLongError("too long")
        self.inputs += texts
        return [[1.0, float(len(t)), 0.0, 0.5] for t in texts]


@pytest.fixture
def fake() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
def embedders(fake: FakeEmbedder) -> dict[str, Any]:
    return {"fake": fake}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {
        "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": MODELS},
        "ingest": {"retry_base_s": 1, "max_attempts": 2},
    }


@pytest.fixture
def writer(client: TestClient, run_cli: Cli, root: str) -> str:
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    return token_for(run_cli, "ann")


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


def put(client: TestClient, token: str, doc_id: str, text: str = TEXT, **body: Any) -> Any:
    r = client.put(f"{BASE}/documents/{doc_id}", json={"text": text, **body}, headers=h(token))
    assert r.status_code == 200, r.text
    return r.json()


def new_index(client: TestClient, root: str, name: str, **body: Any) -> Any:
    return client.post(f"{BASE}/indexes", json={"name": name, **body}, headers=h(root))


def drain(client: TestClient) -> int:
    """Run the queue in the test until it is empty; returns the rows processed."""
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    n = 0
    while client.portal.call(queue.work_once, svc.pool, svc.config, svc.embedders):
        n += 1
        assert n < 200
    return n


def state(db: psycopg.Connection, index: str, doc_id: str) -> dict[str, Any]:
    cur = db.execute(
        "SELECT s.state, s.version, s.n_chunks, s.queued, s.attempts, s.error, s.truncated"
        " FROM document_index_state s JOIN indexes i ON i.id = s.index_id"
        " JOIN documents d ON d.id = s.document_id WHERE i.name = %s AND d.doc_id = %s",
        (index, doc_id),
    )
    row = cur.fetchone()
    assert row is not None
    keys = ("state", "version", "n_chunks", "queued", "attempts", "error", "truncated")
    return dict(zip(keys, row, strict=True))


def chunks(db: psycopg.Connection, index: str, doc_id: str) -> list[dict[str, Any]]:
    cur = db.execute(
        "SELECT c.seq, c.chunk_id, c.doc_version, c.line_start, c.line_end, c.page_start,"
        " c.page_end, c.heading_path, c.lex_len, c.char_start, c.char_end"
        " FROM chunks c JOIN indexes i ON i.id = c.index_id"
        " JOIN documents d ON d.id = c.document_id WHERE i.name = %s AND d.doc_id = %s"
        " ORDER BY c.doc_version, c.seq",
        (index, doc_id),
    )
    keys = (
        "seq",
        "chunk_id",
        "doc_version",
        "line_start",
        "line_end",
        "page_start",
        "page_end",
        "heading_path",
        "lex_len",
        "char_start",
        "char_end",
    )
    return [dict(zip(keys, r, strict=True)) for r in cur.fetchall()]


# the default index and server-side chunking ---------------------------------------------


def test_new_collection_has_a_ready_lexical_default(client: TestClient, writer: str) -> None:
    listed = client.get(f"{BASE}/indexes", headers=h(writer)).json()["indexes"]
    assert [(i["name"], i["status"], i["default"]) for i in listed] == [("default", "ready", True)]
    assert listed[0]["embedding"] is None
    assert listed[0]["lexical_backend"] == "tsvector"
    assert listed[0]["chunker_version"].startswith("markdown/")


def test_put_chunks_into_the_default_index(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    pages = [{"page": 1, "start": 0}, {"page": 2, "start": TEXT.index("## Part 2")}]
    body = put(client, writer, "rb", pages=pages)
    assert body["indexes"] == {"default": "ready"}
    st = state(db, "default", "rb")
    rows = chunks(db, "default", "rb")
    assert st["version"] == content_hash(TEXT)
    assert st["n_chunks"] == len(rows) > 1
    cv = client.get(f"{BASE}/indexes/default", headers=h(writer)).json()["chunker_version"]
    for r in rows:
        assert r["chunk_id"] == chunk_id("rb", st["version"], cv, r["seq"])
        assert r["line_start"] == TEXT.count("\n", 0, r["char_start"]) + 1
        assert r["lex_len"] > 0
    assert rows[0]["page_start"] == 1
    assert rows[-1]["page_end"] == 2
    # the lexical data finds the heading with weight A
    cur = db.execute("SELECT count(*) FROM chunks WHERE tsv @@ to_tsquery('english', 'part & 3')")
    assert cur.fetchone() == (1,)


def test_same_text_in_two_documents(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    put(client, writer, "a", SMALL)
    put(client, writer, "b", SMALL)
    ids_a = {r["chunk_id"] for r in chunks(db, "default", "a")}
    ids_b = {r["chunk_id"] for r in chunks(db, "default", "b")}
    assert ids_a
    assert ids_b
    assert not ids_a & ids_b


def test_replacing_a_document_supersedes_its_chunks(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    put(client, writer, "rb", SMALL)
    old = chunks(db, "default", "rb")
    put(client, writer, "rb", SMALL + "\nA second paragraph.\n")
    new = chunks(db, "default", "rb")
    assert {r["doc_version"] for r in new} == {content_hash(SMALL + "\nA second paragraph.\n")}
    cur = db.execute("SELECT chunk_id, version FROM chunk_history")
    assert {r[0] for r in cur.fetchall()} == {r["chunk_id"] for r in old}


def test_fill_none_leaves_the_document_pending(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    body = put(client, writer, "rb", fill="none")
    assert body["indexes"] == {"default": "pending"}
    assert chunks(db, "default", "rb") == []
    assert put(client, writer, "rb")["indexes"] == {"default": "ready"}


# index lifecycle ----------------------------------------------------------------------------


def test_create_validation(client: TestClient, writer: str, root: str) -> None:
    r = new_index(client, writer, "x")
    assert r.status_code == 403
    cases = {
        "embedding": ("nope", "unknown model"),
        "normaliser": ("nope", "unknown normaliser"),
        "lexical_backend": ("pg_textsearch", "not available"),
        "lexicon": ("missing@latest", "lexicon"),
        "chunker_options": ({"max_chars": 1}, "chunker"),
    }
    for field, (value, needle) in cases.items():
        r = new_index(client, root, "x", **{field: value})
        assert r.status_code == 422, field
        assert needle in " ".join(r.json()["detail"]["problems"]), (field, r.json())
    r = new_index(client, root, "x", embedding="wide")
    assert "HNSW limit" in r.json()["detail"]["problems"][0]
    r = new_index(client, root, "x", embedding="short")
    assert "over the model's 512" in r.json()["detail"]["problems"][0]
    assert new_index(client, root, "default").status_code == 409


def test_status_default_and_delete(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    r = new_index(client, root, "loc", embedding="worker", fill="none")
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "building"
    url = f"{BASE}/indexes/loc"
    assert (
        client.put(f"{BASE}/default-index", json={"index": "loc"}, headers=h(root)).status_code
        == 409
    )
    assert (
        client.put(f"{url}/status", json={"status": "retired"}, headers=h(root)).status_code == 409
    )
    assert client.put(f"{url}/status", json={"status": "ready"}, headers=h(root)).status_code == 200
    assert client.put(f"{BASE}/default-index", json={"index": "loc"}, headers=h(root)).json()[
        "default"
    ]
    assert client.delete(url, headers=h(root)).status_code == 409
    assert (
        client.put(f"{url}/status", json={"status": "retired"}, headers=h(root)).status_code == 409
    )
    client.put(f"{BASE}/default-index", json={"index": "default"}, headers=h(root))
    row = db.execute("SELECT id FROM indexes WHERE name = 'loc'").fetchone()
    assert row is not None
    table = f"chunk_vectors_{row[0]}"
    assert db.execute("SELECT to_regclass(%s)", (table,)).fetchone() != (None,)
    assert client.delete(url, headers=h(root)).status_code == 204
    assert db.execute("SELECT to_regclass(%s)", (table,)).fetchone() == (None,)


def test_deleting_the_collection_drops_vector_tables(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    new_index(client, root, "loc", embedding="worker")
    assert db.execute(
        "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'chunk_vectors_%%'"
        " AND schemaname = current_schema()"
    ).fetchone() == (1,)
    assert client.delete(BASE, headers=h(root)).status_code == 204
    assert db.execute(
        "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'chunk_vectors_%%'"
        " AND schemaname = current_schema()"
    ).fetchone() == (0,)


# the queue ----------------------------------------------------------------------------------


def test_server_fill_of_a_new_index_embeds_through_the_queue(
    client: TestClient, writer: str, root: str, fake: FakeEmbedder, db: psycopg.Connection
) -> None:
    put(client, writer, "rb")
    r = new_index(client, root, "emb", embedding="fake")
    assert r.json()["queued"] == 1
    assert drain(client) == 1
    st = state(db, "emb", "rb")
    assert st["state"] == "ready"
    assert not st["queued"]
    n = st["n_chunks"]
    assert len(fake.inputs) == n
    assert fake.inputs[0].startswith("doc: R_b at LEP | R_b > Part 0\n# R_b\n")
    got = client.get(f"{BASE}/indexes/emb", headers=h(root)).json()
    assert got["states"]["ready"] == 1
    assert got["queued"] == 0


def test_a_too_long_chunk_is_embedded_shortened(
    client: TestClient, writer: str, root: str, fake: FakeEmbedder, db: psycopg.Connection
) -> None:
    fake.max_input_tokens = 1500
    put(client, writer, "rb")
    put(client, writer, "small", SMALL)
    new_index(client, root, "emb", embedding="fake")
    drain(client)
    st = state(db, "emb", "rb")
    assert (st["state"], st["error"]) == ("ready", None)
    rows = chunks(db, "emb", "rb")
    long = [r for r in rows if r["char_end"] - r["char_start"] > 1500]
    assert long  # stored whole, for the lexical leg and for reading
    assert st["truncated"] == len(long)
    assert state(db, "emb", "small")["truncated"] == 0
    assert all(len(i) <= 1500 for i in fake.inputs)
    got = client.get(f"{BASE}/indexes/emb", headers=h(root)).json()
    assert got["truncated_chunks"] == len(long)


def test_a_write_is_lexical_until_embedded(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    new_index(client, root, "emb", embedding="fake")
    body = put(client, writer, "rb")
    assert body["indexes"] == {"default": "ready", "emb": "lexical"}
    assert state(db, "emb", "rb")["version"] == content_hash(TEXT)  # served lexically
    drain(client)
    assert state(db, "emb", "rb")["state"] == "ready"
    # a new version keeps the old one served until it is ready
    put(client, writer, "rb", SMALL)
    st = state(db, "emb", "rb")
    assert (st["state"], st["version"]) == ("lexical", content_hash(TEXT))
    drain(client)
    st = state(db, "emb", "rb")
    assert (st["state"], st["version"]) == ("ready", content_hash(SMALL))
    assert {r["doc_version"] for r in chunks(db, "emb", "rb")} == {content_hash(SMALL)}


@pytest.mark.parametrize("fake", [FakeEmbedder(fail=True)])
def test_failures_retry_then_fail(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    new_index(client, root, "emb", embedding="fake")
    put(client, writer, "rb")
    assert drain(client) == 1
    st = state(db, "emb", "rb")
    assert (st["attempts"], st["state"], st["queued"]) == (1, "lexical", True)
    assert "endpoint is down" in st["error"]
    assert drain(client) == 0  # the retry delay holds it back
    db.execute("UPDATE document_index_state SET lease_until = NULL")
    drain(client)
    st = state(db, "emb", "rb")
    assert (st["state"], st["queued"]) == ("failed", False)
    r = client.post(f"{BASE}/indexes/emb:retry", headers=h(writer))
    assert r.json() == {"queued": 1}
    assert state(db, "emb", "rb")["queued"]


@pytest.mark.parametrize("fake", [FakeEmbedder(fail=True)])
def test_diff_lists_failed_and_a_repost_retries(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    new_index(client, root, "emb", embedding="fake")
    put(client, writer, "rb")
    put(client, writer, "waits", SMALL)
    db.execute(
        "UPDATE document_index_state SET state = 'failed', queued = false, attempts = 5,"
        " error = 'endpoint is down' WHERE document_id ="
        " (SELECT id FROM documents WHERE doc_id = 'rb')"
        " AND index_id = (SELECT id FROM indexes WHERE name = 'emb')"
    )
    meta = payload_hash(None, None, None, None)
    manifest = [
        {"doc_id": "rb", "version": content_hash(TEXT), "metadata_hash": meta},
        {"doc_id": "waits", "version": content_hash(SMALL), "metadata_hash": meta},
    ]
    r = client.post(f"{BASE}/diff", json={"manifest": manifest}, headers=h(writer))
    assert r.json() == {"to_upload": ["rb"], "unchanged": 1}  # "waits" is only lexical

    body = put(client, writer, "rb")
    assert body["changed"] is False
    assert body["indexes"]["emb"] == "lexical"
    st = state(db, "emb", "rb")
    assert (st["state"], st["queued"], st["attempts"], st["error"]) == ("lexical", True, 0, None)
    r = client.post(f"{BASE}/diff", json={"manifest": manifest}, headers=h(writer))
    assert r.json()["to_upload"] == []


# chunk batches from a worker -----------------------------------------------------------------


def batch(client: TestClient, token: str, index: str, **body: Any) -> Any:
    return client.post(f"{BASE}/indexes/{index}/chunks", json=body, headers=h(token))


def test_worker_batches(client: TestClient, writer: str, root: str, db: psycopg.Connection) -> None:
    idx = new_index(client, root, "loc", embedding="worker", fill="none").json()
    put(client, writer, "s", SMALL, fill="none")
    version = content_hash(SMALL)
    start = SMALL.index("One")
    chunk = {
        "seq": 0,
        "char_start": 0,
        "char_end": len(SMALL),
        "heading_path": ["Small"],
        "text": SMALL[start:],
    }
    common = {
        "doc_id": "s",
        "version": version,
        "chunker_version": idx["chunker_version"],
        "embed_fingerprint": idx["embedding"]["fingerprint"],
        "n_chunks": 2,
    }

    r = batch(client, writer, "loc", **common, chunks=[chunk])
    assert r.status_code == 422  # no vectors and the server cannot embed
    r = batch(client, writer, "loc", **common, chunks=[{**chunk, "vector": [1, 0, 0]}])
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "pending"
    assert (
        batch(
            client,
            writer,
            "loc",
            **{**common, "n_chunks": 3},
            chunks=[{**chunk, "vector": [1, 0, 0]}],
        ).status_code
        == 409
    )
    assert (
        batch(
            client,
            writer,
            "loc",
            **common,
            chunks=[{**chunk, "text": "other", "vector": [1, 0, 0]}],
        ).status_code
        == 409
    )
    assert (
        batch(client, writer, "loc", **{**common, "embed_fingerprint": "x"}, chunks=[]).status_code
        == 409
    )
    assert (
        batch(client, writer, "loc", **{**common, "version": "0" * 64}, chunks=[]).status_code
        == 409
    )
    assert (
        batch(
            client, writer, "loc", **common, chunks=[{**chunk, "seq": 1, "vector": [1, 0]}]
        ).status_code
        == 422
    )
    r = batch(client, writer, "loc", **common, chunks=[{**chunk, "seq": 1, "truncated": True}])
    assert r.status_code == 422  # truncated without a vector
    # a resend is idempotent; the second chunk completes the document
    r = batch(
        client,
        writer,
        "loc",
        **common,
        chunks=[
            {**chunk, "vector": [1, 0, 0], "truncated": True},  # not stored, so not counted
            {**chunk, "seq": 1, "vector": [0, 1, 0], "truncated": True},
        ],
    )
    assert r.json()["state"] == "ready"
    assert state(db, "loc", "s")["truncated"] == 1
    assert len(chunks(db, "loc", "s")) == 2


def test_worker_adds_vectors_to_server_chunks(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    idx = new_index(client, root, "loc", embedding="worker").json()
    assert put(client, writer, "s", SMALL)["indexes"]["loc"] == "lexical"
    stored = chunks(db, "loc", "s")
    cur = db.execute(
        "SELECT seq, char_start, char_end, part, heading_path, text FROM chunks c"
        " JOIN indexes i ON i.id = c.index_id WHERE i.name = 'loc' ORDER BY seq"
    )
    posted = [
        {
            "seq": s,
            "char_start": a,
            "char_end": b,
            "part": p,
            "heading_path": list(hp),
            "text": t,
            "vector": [1, 2, 3],
        }
        for s, a, b, p, hp, t in cur.fetchall()
    ]
    r = batch(
        client,
        writer,
        "loc",
        doc_id="s",
        version=content_hash(SMALL),
        chunker_version=idx["chunker_version"],
        embed_fingerprint=idx["embedding"]["fingerprint"],
        n_chunks=len(stored),
        chunks=posted,
    )
    assert r.json()["state"] == "ready", r.text
