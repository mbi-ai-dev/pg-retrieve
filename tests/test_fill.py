"""The embedding worker, `pg-retrieve fill`, against the service (docs/spec.md 10.4)."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, token_for
from psycopg import sql

from pg_retrieve.client import Client
from pg_retrieve.client.fill import FillError, Target, fill, run, target_of
from pg_retrieve.config import EndpointConfig
from pg_retrieve.embedding.openai import Endpoint

pytestmark = pytest.mark.db

COLL = "delphi/notes"
BASE = f"/collections/{COLL}"
DIM = 3

MODELS: dict[str, dict[str, Any]] = {
    "worker": {  # no endpoint: filled by workers only (14.3)
        "model": "qwen-embed",
        "repository": "test/qwen",
        "revision": "1",
        "dimension": DIM,
        "max_input_tokens": 4096,
        "document_prefix": "doc: ",
        "batch_size": 2,
    },
}


def section(n: int) -> str:
    return f"## Part {n}\n\n" + " ".join(["The measured value agrees with the model."] * 40)


TEXT = "---\ntitle: R_b at LEP\n---\n# R_b\n\n" + "\n\n".join(section(i) for i in range(4)) + "\n"
SMALL = "# Small\n\nOne paragraph about b quarks.\n"


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {"models": {"embedding": MODELS}}


@pytest.fixture
def writer(client: TestClient, run_cli: Cli, root: str) -> Client:
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    return Client("http://testserver", token_for(run_cli, "ann"), http=client)


@pytest.fixture
def db(conn: psycopg.Connection, schema: str) -> psycopg.Connection:
    conn.execute(sql.SQL("SET search_path = {}, public").format(sql.Identifier(schema)))
    return conn


class ModelServer:
    """A fake vLLM: lists one model and returns a vector per input; records the inputs."""

    def __init__(self, name: str = "qwen-embed", dim: int = DIM) -> None:
        self.name = name
        self.dim = dim
        self.limit = 100_000  # characters per input
        self.inputs: list[str] = []
        self.asked: set[str] = set()  # model names in embedding requests

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": self.name}]})
        body = json.loads(request.content)
        self.asked.add(body["model"])
        if any(len(t) > self.limit for t in body["input"]):
            message = "This model's maximum context length is 2048 tokens."
            return httpx.Response(400, json={"error": {"message": message}})
        self.inputs += body["input"]
        data = [
            {"index": i, "embedding": ([3.0, 4.0] + [0.0] * self.dim)[: self.dim]}
            for i in range(len(body["input"]))
        ]
        return httpx.Response(200, json={"data": data})

    def endpoint(self) -> Endpoint:
        cfg = EndpointConfig(base_url="http://vllm.test/v1", max_concurrency=2)
        return Endpoint("worker", cfg, None, transport=httpx.MockTransport(self))


def put(client: TestClient, w: Client, doc_id: str, text: str, **body: Any) -> Any:
    r = client.put(
        f"{BASE}/documents/{doc_id}", json={"text": text, **body}, headers=w._http.headers
    )
    assert r.status_code == 200, r.text
    return r.json()


def new_index(client: TestClient, root: str, name: str, **body: Any) -> Any:
    r = client.post(f"{BASE}/indexes", json={"name": name, **body}, headers=h(root))
    assert r.status_code == 201, r.text
    return r.json()


def run_fill(w: Client, target: Target, server: ModelServer, **kw: Any) -> tuple[Any, str]:
    log = io.StringIO()
    cfg = EndpointConfig(base_url="http://vllm.test/v1")
    report = asyncio.run(fill(w, target, cfg, None, log=log, endpoint=server.endpoint(), **kw))
    return report, log.getvalue()


def vectors(db: psycopg.Connection, index: str) -> list[tuple[str, int, list[float]]]:
    cur = db.execute("SELECT id FROM indexes WHERE name = %s", (index,))
    row = cur.fetchone()
    assert row is not None
    cur = db.execute(
        sql.SQL(
            "SELECT d.doc_id, c.seq, v.embedding::real[] FROM {} v"
            " JOIN chunks c ON c.id = v.chunk_row_id JOIN documents d ON d.id = c.document_id"
            " ORDER BY d.doc_id, c.seq"
        ).format(sql.Identifier(f"chunk_vectors_{row[0]}"))
    )
    return [(d, s, list(v)) for d, s, v in cur.fetchall()]


def test_index_exposes_the_model_entry(client: TestClient, writer: Client, root: str) -> None:
    idx = new_index(client, root, "q", embedding="worker", fill="none")
    entry = idx["embedding"]["entry"]
    assert entry["document_prefix"] == "doc: "
    assert "endpoint" not in entry
    assert "backend" not in entry
    assert writer.get_index(COLL, "q")["embedding"]["entry"] == entry


def test_state_listing(client: TestClient, writer: Client, root: str) -> None:
    for i in range(3):
        put(client, writer, f"d{i}", f"# D{i}\n\ntext {i}\n")
    new_index(client, root, "q", embedding="worker", fill="none")
    put(client, writer, "d3", "# D3\n\ntext\n")  # fill server: lexical in q
    got = list(writer.index_documents(COLL, "q", ("pending", "lexical"), page=2))
    assert [(d["doc_id"], d["state"]) for d in got] == [
        ("d0", "pending"),
        ("d1", "pending"),
        ("d2", "pending"),
        ("d3", "lexical"),
    ]
    assert list(writer.index_documents(COLL, "q", ("ready",))) == []
    r = client.get(f"{BASE}/indexes/q/documents?state=done", headers=writer._http.headers)
    assert r.status_code == 422


def test_fill_new_index_and_server_chunks(
    client: TestClient, writer: Client, root: str, db: psycopg.Connection
) -> None:
    put(client, writer, "long", TEXT)
    put(client, writer, "small", SMALL)
    new_index(client, root, "q", embedding="worker", fill="none")  # both pending
    put(client, writer, "later", SMALL.replace("b quarks", "taus"))  # lexical: server chunks
    put(client, writer, "empty", "---\ntitle: nothing\n---\n", fill="none")  # no chunks
    target = target_of(writer, COLL, "q", None)
    server = ModelServer()

    report, log = run_fill(writer, target, server, batch=2, limit=0)
    assert (report.filled, report.failed) == (0, 0)
    report, log = run_fill(writer, target, server, dry_run=True)
    assert "would fill long (pending)" in log
    assert "would fill later (lexical)" in log
    assert server.inputs == []

    report, log = run_fill(writer, target, server, batch=2, jobs=2)
    assert (report.filled, report.failed) == (4, 0), log
    assert "filled long (ready)" in log
    states = writer.get_index(COLL, "q")["states"]
    assert states == {"pending": 0, "lexical": 0, "ready": 4, "failed": 0}
    stored = vectors(db, "q")
    assert {d for d, _, _ in stored} == {"long", "small", "later"}
    assert all(v == pytest.approx([0.6, 0.8, 0.0], abs=1e-3) for _, _, v in stored)  # normalised
    assert server.inputs[0] == "pg-retrieve start-up check"
    assert any(i.startswith("doc: R_b at LEP | R_b > Part 0\n") for i in server.inputs)  # 12.8

    # nothing left: the next run does nothing and does not call the model
    server.inputs.clear()
    report, _ = run_fill(writer, target, server)
    assert (report.filled, report.failed) == (0, 0)
    assert server.inputs == []  # not even the check

    # the index serves search once ready, with vectors from the worker
    r = client.put(f"{BASE}/indexes/q/status", json={"status": "ready"}, headers=h(root))
    assert r.status_code == 200, r.text


def test_too_long_chunks_are_shortened_and_counted(
    client: TestClient, writer: Client, root: str, db: psycopg.Connection
) -> None:
    put(client, writer, "long", TEXT, fill="none")
    put(client, writer, "small", SMALL, fill="none")
    new_index(client, root, "q", embedding="worker", fill="none")
    server = ModelServer()
    server.limit = 1500
    report, log = run_fill(writer, target_of(writer, COLL, "q", None), server)
    assert (report.filled, report.failed) == (2, 0), log
    assert report.truncated > 0
    assert f"filled long (ready, {report.truncated} truncated)" in log
    assert "filled small (ready)" in log
    assert writer.get_index(COLL, "q")["truncated_chunks"] == report.truncated


def test_checks_before_work(client: TestClient, writer: Client, root: str) -> None:
    new_index(client, root, "lex", embedding=None)
    with pytest.raises(FillError, match="lexical-only"):
        target_of(writer, COLL, "lex", None)

    new_index(client, root, "q", embedding="worker", fill="none")
    put(client, writer, "small", SMALL)
    target = target_of(writer, COLL, "q", None)
    with pytest.raises(FillError, match="not listed"):
        run_fill(writer, target, ModelServer(name="other"))
    with pytest.raises(FillError, match="dimensions"):
        run_fill(writer, target, ModelServer(dim=4))

    # a serving name differs from the entry's: the fingerprint does not include it
    other = target_of(writer, COLL, "q", "other")
    assert other.fingerprint == target.fingerprint
    server = ModelServer(name="other")
    report, _ = run_fill(writer, other, server)
    assert report.filled == 1
    assert server.asked == {"other"}


def test_chunker_mismatch(
    client: TestClient, writer: Client, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    new_index(client, root, "q", embedding="worker", fill="none")
    from pg_retrieve.chunking import markdown

    monkeypatch.setattr(markdown.MarkdownChunker, "version", "999")
    with pytest.raises(FillError, match="install the service's"):
        target_of(writer, COLL, "q", None)


def test_changed_document_fails_and_exit_codes(
    client: TestClient,
    writer: Client,
    root: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    new_index(client, root, "q", embedding="worker", fill="none")
    put(client, writer, "small", SMALL, fill="none")
    target = target_of(writer, COLL, "q", None)
    server = ModelServer()

    real = writer.get_document

    def stale(collection: str, doc_id: str) -> dict[str, Any]:
        doc = real(collection, doc_id)
        put(client, writer, doc_id, SMALL + "\nMore.\n", fill="none")  # changed meanwhile
        return doc

    monkeypatch.setattr(writer, "get_document", stale)
    report, log = run_fill(writer, target, server, check=False)  # the check reads too
    assert (report.filled, report.failed) == (0, 1)
    assert "failed small: 409 version_mismatch" in log
    monkeypatch.setattr(writer, "get_document", real)

    args = argparse.Namespace(
        collection=COLL,
        index="q",
        embed_url=None,
        embed_model=None,
        jobs=1,
        concurrency=1,
        batch=256,
        timeout=1.0,
        limit=None,
        dry_run=False,
        skip_check=False,
        url=None,
    )
    monkeypatch.delenv("PG_RETRIEVE_EMBED_URL", raising=False)
    assert run(args, writer) == 2  # no model server
    args.dry_run = True
    assert run(args, writer) == 0
    assert "0 filled, 0 failed" in capsys.readouterr().out
    args.dry_run, args.index = False, "missing"
    args.embed_url = "http://vllm.test/v1"
    assert run(args, writer) == 1  # 404 from the service
