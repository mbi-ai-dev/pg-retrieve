"""The compatibility check, `pg-retrieve embed-check`, and the `:embed` route (14.3)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from helpers import Cli, h, make_collection, rebuild, token_for

from pg_retrieve.chunking import markdown
from pg_retrieve.client import Client
from pg_retrieve.client.check import check, run
from pg_retrieve.client.fill import FillError, fill, target_of
from pg_retrieve.config import EmbeddingModel, EndpointConfig
from pg_retrieve.embedding import EmbeddingError
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder

pytestmark = pytest.mark.db

COLL = "delphi/notes"
BASE = f"/collections/{COLL}"
DIM = 3

GEMMA: dict[str, Any] = {
    "endpoint": "gw",
    "model": "gemma-on-gateway",
    "repository": "test/gemma",
    "revision": "1",
    "dimension": DIM,
    "max_input_tokens": 4096,
    "query_prefix": "task: search result | query: ",
    "document_prefix": "title: {title} | text: ",
    "batch_size": 4,
}
MODELS = {
    "gemma": GEMMA,
    "worker": {**GEMMA, "endpoint": None, "model": "w", "repository": "test/other"},
}


def vec(text: str) -> list[float]:
    """A deterministic vector per text, so equal inputs give equal vectors."""
    d = hashlib.sha256(text.encode()).digest()
    return [d[0] + 1.0, d[1] + 1.0, d[2] + 1.0]


class Gateway:
    """The service's embedder for `gemma`."""

    def __init__(self) -> None:
        spec = EmbeddingModel.model_validate(GEMMA)
        self.fingerprint = spec.fingerprint
        self.dimension = DIM
        self.batch_size = 4
        self.max_input_tokens = spec.max_input_tokens
        self.document_prefix = spec.document_prefix
        self.query_prefix = spec.query_prefix
        self.available = True
        self.fail = False
        self.inputs: list[str] = []

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self.fail:
            raise EmbeddingError("the endpoint is down")
        self.inputs += texts
        return [vec(t) for t in texts]


class Local:
    """A fake vLLM next to the worker; `alter` changes what it embeds."""

    def __init__(self, alter: Callable[[str], str] = lambda t: t) -> None:
        self.alter = alter
        self.limit = 100_000  # characters per input

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gemma-on-gateway"}]})
        texts = json.loads(request.content)["input"]
        if any(len(t) > self.limit for t in texts):
            message = "This model's maximum context length is 2048 tokens."
            return httpx.Response(400, json={"error": {"message": message}})
        data = [{"index": i, "embedding": vec(self.alter(t))} for i, t in enumerate(texts)]
        return httpx.Response(200, json={"data": data})

    def endpoint(self) -> Endpoint:
        cfg = EndpointConfig(base_url="http://vllm.test/v1")
        return Endpoint("worker", cfg, None, transport=httpx.MockTransport(self))


@pytest.fixture
def gateway() -> Gateway:
    return Gateway()


@pytest.fixture
def embedders(gateway: Gateway) -> dict[str, Any]:
    return {"gemma": gateway}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return {
        "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": MODELS},
        "embed": {"check_max_texts": 20, "check_max_chars": 5000},
        "ingest": {"embed_concurrency": 0},
    }


@pytest.fixture
def writer(client: TestClient, run_cli: Cli, root: str) -> Client:
    make_collection(client, root, COLL)
    run_cli("principal", "create", "ann")
    run_cli("grant", "principal", "ann", COLL, "write")
    w = Client("http://testserver", token_for(run_cli, "ann"), http=client)
    for i in range(5):
        body = {"text": f"---\ntitle: Note {i}\n---\n# N{i}\n\n## Part\n\nText {i} on b quarks.\n"}
        r = client.put(f"{BASE}/documents/n{i}", json=body, headers=w._http.headers)
        assert r.status_code == 200, r.text
    return w


def local_embedder(target: Any, server: Local) -> OpenAIEmbedder:
    return OpenAIEmbedder("worker", target.model, server.endpoint())


def test_embed_route(
    client: TestClient, writer: Client, root: str, run_cli: Cli, gateway: Gateway
) -> None:
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    got = writer.embed(COLL, ["a", "b"])
    assert got["model"] == "gemma"
    assert got["vectors"] == [vec("a"), vec("b")]  # as given: no prefix added
    assert gateway.inputs == ["a", "b"]

    url, hd = f"{BASE}/index:embed", writer._http.headers
    r = client.post(url, json={"inputs": ["x"] * 21}, headers=hd)
    assert r.status_code == 422
    r = client.post(url, json={"inputs": ["x" * 5001]}, headers=hd)
    assert r.json()["detail"]["problems"] == ["inputs[0]: at most 5000 characters"]
    gateway.fail = True
    assert client.post(url, json={"inputs": ["x"]}, headers=hd).status_code == 502
    gateway.fail = False

    rebuild(client, root, COLL, embedding="worker", fill="none")
    r = client.post(url, json={"inputs": ["x"]}, headers=hd)
    assert (r.status_code, r.json()["error"]) == (409, "not_callable")
    rebuild(client, root, COLL, embedding=None)
    r = client.post(url, json={"inputs": ["x"]}, headers=hd)
    assert r.status_code == 422  # lexical-only

    run_cli("principal", "create", "rita")
    run_cli("grant", "principal", "rita", COLL, "read")
    r = client.post(url, json={"inputs": ["x"]}, headers=h(token_for(run_cli, "rita")))
    assert r.status_code == 403


def test_same_server_behaviour_passes(client: TestClient, writer: Client, root: str) -> None:
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    target = target_of(writer, COLL, None)
    result = asyncio.run(check(writer, target, local_embedder(target, Local()), samples=3))
    assert result.passed
    assert result.samples == 3
    assert result.documents["min"] == pytest.approx(1.0)
    assert result.queries["min"] == pytest.approx(1.0)
    assert result.nearest_agree == 1.0
    assert (result.repository, result.service_model, result.worker_model) == (
        "test/gemma",
        "gemma",
        "gemma-on-gateway",
    )


def test_a_too_long_sample_goes_to_both_servers_as_cut(
    client: TestClient, writer: Client, root: str, gateway: Gateway
) -> None:
    text = "---\ntitle: Long\n---\n# L\n\n" + "0.193 0.014 " * 250 + "\n"
    r = client.put(f"{BASE}/documents/long", json={"text": text}, headers=writer._http.headers)
    assert r.status_code == 200, r.text
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    target = target_of(writer, COLL, None)
    local = Local()
    local.limit = 1500
    result = asyncio.run(check(writer, target, local_embedder(target, local)))
    assert result.passed
    assert result.documents["min"] == pytest.approx(1.0)
    cut = [i for i in gateway.inputs if i.startswith("title: Long | text: ")]
    assert len(cut) == 1
    assert 1200 <= len(cut[0]) <= 1500


def test_a_server_side_prefix_fails(
    client: TestClient, writer: Client, root: str, gateway: Gateway
) -> None:
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    target = target_of(writer, COLL, None)
    local = Local(lambda t: "task: search result | query: " + t)  # adds its own prefix
    result = asyncio.run(check(writer, target, local_embedder(target, local)))
    assert not result.passed
    assert len(result.worst) == 3
    assert "a prefix one of them adds itself" in result.lines()[-1]
    # the inputs carry the prompts: the title in the document prefix, the query prefix
    assert any(i.startswith("title: Note 0 | text: N0 > Part\n") for i in gateway.inputs)
    assert "task: search result | query: Note 0" in gateway.inputs


def test_fill_checks_first(client: TestClient, writer: Client, root: str) -> None:
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    target = target_of(writer, COLL, None)
    cfg = EndpointConfig(base_url="http://vllm.test/v1")
    bad = Local(lambda t: t + " ")

    with pytest.raises(FillError, match="compatibility check failed"):
        asyncio.run(fill(writer, target, cfg, None, log=io.StringIO(), endpoint=bad.endpoint()))
    assert writer.get_index(COLL)["states"]["ready"] == 0

    log = io.StringIO()
    report = asyncio.run(fill(writer, target, cfg, None, log=log, endpoint=Local().endpoint()))
    assert "passed: lowest cosine" in log.getvalue()
    assert (report.filled, report.failed) == (5, 0)

    # a worker-only model: nothing to compare, the fill goes on
    rebuild(client, root, COLL, embedding="worker", fill="none")
    w = target_of(writer, COLL, "gemma-on-gateway")
    log = io.StringIO()
    report = asyncio.run(fill(writer, w, cfg, None, log=log, endpoint=Local().endpoint()))
    assert "nothing to compare" in log.getvalue()
    assert report.filled == 5


def test_command(
    client: TestClient,
    writer: Client,
    root: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rebuild(client, root, COLL, embedding="gemma", fill="none")
    args = argparse.Namespace(
        collection=COLL,
        embed_url=None,
        embed_model=None,
        samples=4,
        min_cosine=0.99,
        timeout=1.0,
        json=True,
        url=None,
    )
    monkeypatch.delenv("PG_RETRIEVE_EMBED_URL", raising=False)
    assert run(args, writer) == 2
    args.embed_url = "http://vllm.test/v1"
    local = Local()
    real = Endpoint.__init__

    def mocked(self: Endpoint, name: str, cfg: EndpointConfig, key: str | None, **_: Any) -> None:
        real(self, name, cfg, key, transport=httpx.MockTransport(local))

    monkeypatch.setattr(Endpoint, "__init__", mocked)
    assert run(args, writer) == 0
    text = capsys.readouterr().out
    out = json.loads(text[text.index('{\n  "passed"') :])  # after the app's log lines
    assert out["passed"] is True
    assert out["fingerprint"] == writer.get_index(COLL)["embedding"]["fingerprint"]

    # before the rebuild for a new chunker the index still has the old version
    with monkeypatch.context() as m:
        m.setattr(markdown.MarkdownChunker, "version", "999")
        assert run(args, writer) == 0
        with pytest.raises(FillError, match="install the service's"):
            target_of(writer, COLL, None)
    capsys.readouterr()

    local.alter = lambda t: t.upper()
    args.json = False
    assert run(args, writer) == 1
    assert "\nFAILED: lowest cosine" in "\n" + capsys.readouterr().out
