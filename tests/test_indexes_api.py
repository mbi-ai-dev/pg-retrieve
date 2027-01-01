"""The index, server-side filling, chunk batches and the queue (docs/spec.md 3, 9.3, 10)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, configure, h, make_collection, rebuild, token_for
from psycopg import sql

from pg_retrieve.client import content_hash, payload_hash
from pg_retrieve.config import SERVICE_SETTINGS, EmbeddingModel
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


def drain(client: TestClient) -> int:
    """Run the queue in the test until it is empty; returns the rows processed."""
    svc = client.app.state.service  # type: ignore[attr-defined]
    assert client.portal is not None
    n = 0
    while client.portal.call(queue.work_once, svc.pool, svc.config, svc.embedders):
        n += 1
        assert n < 200
    return n


def state(db: psycopg.Connection, doc_id: str) -> dict[str, Any]:
    cur = db.execute(
        "SELECT s.state, s.version, s.n_chunks, s.queued, s.attempts, s.error, s.truncated"
        " FROM document_index_state s JOIN documents d ON d.id = s.document_id"
        " WHERE d.doc_id = %s",
        (doc_id,),
    )
    row = cur.fetchone()
    assert row is not None
    keys = ("state", "version", "n_chunks", "queued", "attempts", "error", "truncated")
    return dict(zip(keys, row, strict=True))


def chunks(db: psycopg.Connection, doc_id: str) -> list[dict[str, Any]]:
    cur = db.execute(
        "SELECT c.seq, c.chunk_id, c.doc_version, c.line_start, c.line_end, c.page_start,"
        " c.page_end, c.heading_path, c.lex_len, c.char_start, c.char_end"
        " FROM chunks c JOIN documents d ON d.id = c.document_id WHERE d.doc_id = %s"
        " ORDER BY c.doc_version, c.seq",
        (doc_id,),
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


# a new collection and server-side chunking ---------------------------------------------


def test_new_collection_has_a_lexical_index(client: TestClient, writer: str) -> None:
    got = client.get(f"{BASE}/index", headers=h(writer)).json()
    assert got["embedding"] is None
    assert got["lexical_backend"] == "tsvector"
    assert got["chunker_version"].startswith("markdown/")
    assert (got["documents"], got["queued"], got["lex_stats"]) == (0, 0, None)


def test_put_chunks_the_document(client: TestClient, writer: str, db: psycopg.Connection) -> None:
    pages = [{"page": 1, "start": 0}, {"page": 2, "start": TEXT.index("## Part 2")}]
    body = put(client, writer, "rb", pages=pages)
    assert body["state"] == "ready"
    st = state(db, "rb")
    rows = chunks(db, "rb")
    assert st["version"] == content_hash(TEXT)
    assert st["n_chunks"] == len(rows) > 1
    cv = client.get(f"{BASE}/index", headers=h(writer)).json()["chunker_version"]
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
    ids_a = {r["chunk_id"] for r in chunks(db, "a")}
    ids_b = {r["chunk_id"] for r in chunks(db, "b")}
    assert ids_a
    assert ids_b
    assert not ids_a & ids_b


def test_replacing_a_document_supersedes_its_chunks(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    put(client, writer, "rb", SMALL)
    old = chunks(db, "rb")
    put(client, writer, "rb", SMALL + "\nA second paragraph.\n")
    new = chunks(db, "rb")
    assert {r["doc_version"] for r in new} == {content_hash(SMALL + "\nA second paragraph.\n")}
    cur = db.execute("SELECT chunk_id, version FROM chunk_history")
    assert {r[0] for r in cur.fetchall()} == {r["chunk_id"] for r in old}


def test_fill_none_leaves_the_document_pending(
    client: TestClient, writer: str, db: psycopg.Connection
) -> None:
    body = put(client, writer, "rb", fill="none")
    assert body["state"] == "pending"
    assert chunks(db, "rb") == []
    assert put(client, writer, "rb")["state"] == "ready"


# settings -----------------------------------------------------------------------------------


def test_settings_are_checked(client: TestClient, writer: str, root: str) -> None:
    url = f"{BASE}/index:rebuild"
    assert client.post(url, json={}, headers=h(writer)).status_code == 403
    before = client.get(f"{BASE}/index", headers=h(root)).json()

    def problems(**body: Any) -> str:
        r = client.post(url, json=body, headers=h(root))
        assert r.status_code == 422, r.text
        return " ".join(r.json()["detail"]["problems"])

    assert "chunker" in problems(chunker_options={"max_chars": 1})
    assert "no embedding model" in problems(vectors=True)
    for name in SERVICE_SETTINGS:  # of earlier versions: the answer names the new place
        r = client.post(url, json={name: None}, headers=h(root))
        assert r.status_code == 422
        assert f"index.{name}" in r.json()["detail"]["errors"][0]["message"]
    bad: list[tuple[dict[str, Any], str]] = [
        ({"normaliser": "nope"}, "unknown normaliser"),
        ({"normaliser": "physics"}, "needs a lexicon"),
        ({"lexicon": "missing@1"}, "index.lexicon"),
        ({"lexical_backend": "pg_textsearch"}, "not available"),
    ]
    good = client.app.state.service.config  # type: ignore[attr-defined]
    for changes, needle in bad:
        configure(client, **changes)
        assert needle in problems()
        client.app.state.service.config = good  # type: ignore[attr-defined]
    for name, needle in (("wide", "HNSW limit"), ("short", "over the model's 512")):
        configure(client, embedding=name)
        assert needle in problems(vectors=True)
        client.app.state.service.config = good  # type: ignore[attr-defined]
    assert client.get(f"{BASE}/index", headers=h(root)).json() == before


def test_outdated_indexes(client: TestClient, writer: str, root: str) -> None:
    def outdated() -> list[str]:
        return list(client.get(f"{BASE}/index", headers=h(writer)).json()["outdated"])

    assert outdated() == []
    configure(client, embedding="fake")
    assert outdated() == []  # without vectors by the collection's choice
    rebuild(client, root, COLL, vectors=True)
    assert outdated() == []
    configure(client, embedding="worker", normaliser="physics", lexicon="physics@1")
    assert outdated() == ["embedding", "normaliser", "lexicon"]
    got = rebuild(client, root, COLL)  # an empty body brings it up to date
    assert got["removed"] == ["vectors", "lexical"]
    assert got["embedding"]["model"] == "worker"
    assert outdated() == []
    rebuild(client, root, COLL, vectors=False)
    assert outdated() == []
    assert rebuild(client, root, COLL)["embedding"] is None  # and stays without


def test_deleting_the_collection_drops_the_vector_table(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    rebuild(client, root, COLL, embedding="worker")
    assert vector_tables(db) == 1
    assert client.delete(BASE, headers=h(root)).status_code == 204
    assert vector_tables(db) == 0


def vector_tables(db: psycopg.Connection) -> int:
    row = db.execute(
        "SELECT count(*) FROM pg_tables WHERE tablename LIKE 'chunk_vectors_%%'"
        " AND schemaname = current_schema()"
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_info_reports_what_each_readable_collection_uses(
    client: TestClient, writer: str, root: str, fake: FakeEmbedder
) -> None:
    make_collection(client, root, "other/secret")
    r = client.post("/lexicons/vocab", json={"units": ["GeV"]}, headers=h(root))
    assert r.status_code in (200, 201), r.text
    rebuild(client, root, COLL, embedding="fake", normaliser="physics", lexicon="vocab@1")

    info = client.get("/info", headers=h(writer)).json()
    assert info["models"]["embedding"] is not None
    assert set(info["collections"]) == {COLL}  # the other one is not mentioned
    assert "secret" not in str(info)
    got = info["collections"][COLL]
    settings = client.get(f"{BASE}/index", headers=h(writer)).json()
    assert got["index"] == {k: settings[k] for k in got["index"]}
    assert got["index"]["embedding"]["fingerprint"] == fake.fingerprint
    assert got["index"]["embedding"]["entry"]["repository"] == "test/fake"
    assert got["index"]["chunker_options"]["max_chars"] > 0
    assert got["index"]["lexicon"] == "vocab@1"
    listed = client.get("/collections", headers=h(writer)).json()["collections"]
    assert got["profile"] == listed[0]["profile"]

    assert set(client.get("/info", headers=h(root)).json()["collections"]) == {COLL, "other/secret"}
    narrow = client.post(
        "/me/tokens", json={"label": "none", "collection_pattern": "x/*"}, headers=h(writer)
    )
    assert narrow.status_code == 201, narrow.text
    assert client.get("/info", headers=h(narrow.json()["token"])).json()["collections"] == {}


# the queue ----------------------------------------------------------------------------------


def test_a_new_embedding_is_filled_through_the_queue(
    client: TestClient, writer: str, root: str, fake: FakeEmbedder, db: psycopg.Connection
) -> None:
    put(client, writer, "rb")
    assert rebuild(client, root, COLL, embedding="fake")["queued"] == 1
    assert drain(client) == 1
    st = state(db, "rb")
    assert st["state"] == "ready"
    assert not st["queued"]
    n = st["n_chunks"]
    assert len(fake.inputs) == n
    assert fake.inputs[0].startswith("doc: R_b at LEP | R_b > Part 0\n# R_b\n")
    got = client.get(f"{BASE}/index", headers=h(root)).json()
    assert got["states"]["ready"] == 1
    assert got["queued"] == 0


def test_a_too_long_chunk_is_embedded_shortened(
    client: TestClient, writer: str, root: str, fake: FakeEmbedder, db: psycopg.Connection
) -> None:
    fake.max_input_tokens = 1500
    put(client, writer, "rb")
    put(client, writer, "small", SMALL)
    rebuild(client, root, COLL, embedding="fake")
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["error"]) == ("ready", None)
    rows = chunks(db, "rb")
    long = [r for r in rows if r["char_end"] - r["char_start"] > 1500]
    assert long  # stored whole, for the lexical leg and for reading
    assert st["truncated"] == len(long)
    assert state(db, "small")["truncated"] == 0
    assert all(len(i) <= 1500 for i in fake.inputs)
    got = client.get(f"{BASE}/index", headers=h(root)).json()
    assert got["truncated_chunks"] == len(long)


def test_a_write_is_lexical_until_embedded(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    body = put(client, writer, "rb")
    assert body["state"] == "lexical"
    assert state(db, "rb")["version"] == content_hash(TEXT)  # served lexically
    drain(client)
    assert state(db, "rb")["state"] == "ready"
    # a new version keeps the old one served until it is ready
    put(client, writer, "rb", SMALL)
    st = state(db, "rb")
    assert (st["state"], st["version"]) == ("lexical", content_hash(TEXT))
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["version"]) == ("ready", content_hash(SMALL))
    assert {r["doc_version"] for r in chunks(db, "rb")} == {content_hash(SMALL)}


@pytest.mark.parametrize("fake", [FakeEmbedder(fail=True)])
def test_failures_retry_then_fail(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "rb")
    assert drain(client) == 1
    st = state(db, "rb")
    assert (st["attempts"], st["state"], st["queued"]) == (1, "lexical", True)
    assert "endpoint is down" in st["error"]
    assert drain(client) == 0  # the retry delay holds it back
    db.execute("UPDATE document_index_state SET lease_until = NULL")
    drain(client)
    st = state(db, "rb")
    assert (st["state"], st["queued"]) == ("failed", False)
    r = client.post(f"{BASE}/index:retry", headers=h(writer))
    assert r.json() == {"queued": 1}
    assert state(db, "rb")["queued"]


@pytest.mark.parametrize("fake", [FakeEmbedder(fail=True)])
def test_diff_lists_failed_and_a_repost_retries(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "rb")
    put(client, writer, "waits", SMALL)
    db.execute(
        "UPDATE document_index_state SET state = 'failed', queued = false, attempts = 5,"
        " error = 'endpoint is down' WHERE document_id ="
        " (SELECT id FROM documents WHERE doc_id = 'rb')"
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
    assert body["state"] == "lexical"
    st = state(db, "rb")
    assert (st["state"], st["queued"], st["attempts"], st["error"]) == ("lexical", True, 0, None)
    r = client.post(f"{BASE}/diff", json={"manifest": manifest}, headers=h(writer))
    assert r.json()["to_upload"] == []


# chunk batches from a worker -----------------------------------------------------------------


def batch(client: TestClient, token: str, **body: Any) -> Any:
    return client.post(f"{BASE}/index/chunks", json=body, headers=h(token))


def test_worker_batches(client: TestClient, writer: str, root: str, db: psycopg.Connection) -> None:
    idx = rebuild(client, root, COLL, embedding="worker", fill="none")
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

    r = batch(client, writer, **common, chunks=[chunk])
    assert r.status_code == 422  # no vectors and the server cannot embed
    r = batch(client, writer, **common, chunks=[{**chunk, "vector": [1, 0, 0]}])
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "pending"
    assert (
        batch(
            client,
            writer,
            **{**common, "n_chunks": 3},
            chunks=[{**chunk, "vector": [1, 0, 0]}],
        ).status_code
        == 409
    )
    assert (
        batch(
            client,
            writer,
            **common,
            chunks=[{**chunk, "text": "other", "vector": [1, 0, 0]}],
        ).status_code
        == 409
    )
    assert (
        batch(client, writer, **{**common, "embed_fingerprint": "x"}, chunks=[]).status_code == 409
    )
    assert batch(client, writer, **{**common, "version": "0" * 64}, chunks=[]).status_code == 409
    assert (
        batch(client, writer, **common, chunks=[{**chunk, "seq": 1, "vector": [1, 0]}]).status_code
        == 422
    )
    r = batch(client, writer, **common, chunks=[{**chunk, "seq": 1, "truncated": True}])
    assert r.status_code == 422  # truncated without a vector
    # a resend is idempotent; the second chunk completes the document
    r = batch(
        client,
        writer,
        **common,
        chunks=[
            {**chunk, "vector": [1, 0, 0], "truncated": True},  # not stored, so not counted
            {**chunk, "seq": 1, "vector": [0, 1, 0], "truncated": True},
        ],
    )
    assert r.json()["state"] == "ready"
    assert state(db, "s")["truncated"] == 1
    assert len(chunks(db, "s")) == 2


def test_worker_adds_vectors_to_server_chunks(
    client: TestClient, writer: str, root: str, db: psycopg.Connection
) -> None:
    idx = rebuild(client, root, COLL, embedding="worker")
    assert put(client, writer, "s", SMALL)["state"] == "lexical"
    stored = chunks(db, "s")
    cur = db.execute(
        "SELECT seq, char_start, char_end, part, heading_path, text FROM chunks ORDER BY seq"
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
        doc_id="s",
        version=content_hash(SMALL),
        chunker_version=idx["chunker_version"],
        embed_fingerprint=idx["embedding"]["fingerprint"],
        n_chunks=len(stored),
        chunks=posted,
    )
    assert r.json()["state"] == "ready", r.text
