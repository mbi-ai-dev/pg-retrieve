"""Expansion, protection, leg weights and rerank through `POST /search` (13.3, 13.6, 13.8)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from test_search_legs import COLL, MODEL, corpus, embedders, search  # noqa: F401

from pg_retrieve.chat import Answer, ChatError
from pg_retrieve.search import pipeline

pytestmark = pytest.mark.db

EXPANSION = "lex: charm lifetime\nvec: how long does the charm quark live\nhyde: Charm lives."


class FakeChat:
    """Expands with fixed lines; judges passages about `relevant` words as relevant."""

    name = "small"

    def __init__(self) -> None:
        self.expansion = EXPANSION
        self.relevant = ("charm",)
        self.no_logprobs: tuple[str, ...] = ()  # passages with these words get none
        self.fail = False
        self.calls: list[str] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Answer:
        self.calls.append("rerank" if kw.get("top_logprobs") else "expand")
        if self.fail:
            raise ChatError("down")
        if not kw.get("top_logprobs"):
            return Answer(self.expansion, None)
        passage = user.split("Passage:", 1)[1].lower()
        if any(w in passage for w in self.no_logprobs):
            return Answer("yes", None)
        if any(w in passage for w in self.relevant):
            return Answer("Yes", [("Yes", -0.01), ("no", -5.0)])
        return Answer("no", [("no", -0.01), ("Yes", -5.0)])


@pytest.fixture
def fake() -> FakeChat:
    return FakeChat()


@pytest.fixture
def chats(fake: FakeChat) -> dict[str, Any]:
    return {"small": fake}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return stage_config()


def stage_config() -> dict[str, Any]:
    chat = {"backend": "openai", "endpoint": "gw", "model": "gemma"}
    return {
        "models": {
            "endpoints": {"gw": {"base_url": "http://unused"}},
            "embedding": {"bow": MODEL},
            "chat": {"small": chat},
        },
        "index": {
            "defaults": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@latest"}
        },
        "search": {"expand": {"model": "small"}, "rerank": {"model": "small"}},
    }


def test_expansion(client: TestClient, corpus: str, fake: FakeChat) -> None:  # noqa: F811
    body = search(client, corpus, query="lifetime", expand=True).json()
    assert body["stages"]["expansion"] == "ok"
    assert body["expansion_prompt"] == {"name": "expand_default", "version": 1}
    lex = {(q["text"], q["source"], q["expanded"]) for q in body["queries"]["lex"]}
    assert lex == {("lifetime", "original", False), ("charm lifetime", "lex", True)}
    vec = [q["text"] for q in body["queries"]["vec"]]
    assert vec == ["lifetime", "how long does the charm quark live"]  # hyde is off
    assert body["protect"] == 0
    search(client, corpus, query="lifetime", expand=True)
    assert fake.calls == ["expand"]  # the second search used the cache

    fake.fail = True
    body = search(client, corpus, query="charm", expand=True).json()
    assert body["stages"]["expansion"] == "failed"
    assert [q["text"] for q in body["queries"]["lex"]] == ["charm"]
    assert body["hits"]
    body = search(client, corpus, query="charm", lex=["charm"], expand=True).json()
    assert body["stages"]["expansion"] == "off"
    assert search(client, corpus, query="charm").json()["stages"]["expansion"] == "off"


def test_protect_and_leg_weights(client: TestClient, corpus: str) -> None:  # noqa: F811
    fused = search(client, corpus, query="lifetime", expand=True, limit=3).json()
    plain = search(client, corpus, query="lifetime", limit=3).json()
    body = search(client, corpus, query="lifetime", expand=True, protect=1, limit=3).json()
    assert body["protect"] == 1
    top = body["hits"][0]
    assert top["scores"]["protected"] is True
    assert top["chunk_id"] == plain["hits"][0]["chunk_id"]
    assert sum("protected" in h["scores"] for h in body["hits"]) == 1
    assert {h["chunk_id"] for h in body["hits"]} <= {h["chunk_id"] for h in fused["hits"]} | {
        top["chunk_id"]
    }
    assert search(client, corpus, query="lifetime", protect=1).json()["protect"] == 0

    body = search(client, corpus, query="lifetime", leg_weights={"lex": 3}).json()
    assert body["leg_weights"] == {"lex": 3, "vec": 1}
    for bad in ({"lex": 0}, {"vec": 11}, {"other": 1}):
        r = search(client, corpus, query="lifetime", leg_weights=bad)
        assert r.status_code == 422, bad
    assert search(client, corpus, query="x", protect=51).status_code == 422


def test_rerank(client: TestClient, corpus: str, fake: FakeChat) -> None:  # noqa: F811
    off = search(client, corpus, query="lifetime quark").json()
    body = search(client, corpus, query="lifetime quark", rerank=True).json()
    assert body["stages"]["rerank"] == "ok"
    assert body["hits"][0]["doc_id"] == "charm"
    finals = [h["scores"]["final"] for h in body["hits"]]
    assert finals == sorted(finals, reverse=True)
    assert all(h["scores"]["rerank"] is not None for h in body["hits"])
    assert {h["chunk_id"] for h in body["hits"]} == {h["chunk_id"] for h in off["hits"]}

    fake.no_logprobs = ("strong",)
    body = search(client, corpus, query="quark coupling", rerank=True).json()
    plain = search(client, corpus, query="quark coupling").json()
    assert body["stages"]["rerank"] == "partial"
    assert [h["chunk_id"] for h in body["hits"]] == [h["chunk_id"] for h in plain["hits"]]
    assert all(h["scores"]["final"] == h["scores"]["rrf"] for h in body["hits"])
    scored = {h["doc_id"]: h["scores"]["rerank"] for h in body["hits"]}
    assert scored["alphas"] is None
    assert any(v is not None for v in scored.values())

    fake.fail = True
    body = search(client, corpus, query="charm lifetime", rerank=True).json()
    assert body["stages"]["rerank"] == "failed"
    assert body["hits"]


# spans (15.3) ------------------------------------------------------------------------------


def test_stage_spans(
    client: TestClient,
    corpus: str,  # noqa: F811
    spans: InMemorySpanExporter,
) -> None:
    spans.clear()
    body = search(client, corpus, query="lifetime quark", expand=True, rerank=True,
                  expand_hits=True).json()  # fmt: skip
    got = spans.get_finished_spans()
    (top,) = [s for s in got if s.name == "search"]
    stages = [s for s in got if s.name.startswith("search.")]
    names = sorted({s.name for s in stages})
    assert names == ["search.expand", "search.expand_hits", "search.fuse", "search.lex",
                     "search.rerank", "search.vec"]  # fmt: skip
    assert all(s.parent is not None and s.parent.span_id == top.context.span_id for s in stages)
    n_lex, n_vec = len(body["queries"]["lex"]), len(body["queries"]["vec"])
    assert sum(s.name == "search.lex" for s in stages) == n_lex  # one collection
    assert sum(s.name == "search.vec" for s in stages) == n_vec

    def attrs(name: str) -> dict[str, Any]:
        (span,) = [s for s in stages if s.name == name]
        return dict(span.attributes or {})

    assert attrs("search.expand")["pg_retrieve.stage.status"] == "ok"
    assert attrs("search.expand")["pg_retrieve.cache_hit"] is False
    assert attrs("search.rerank")["pg_retrieve.stage.status"] == "ok"
    assert (
        attrs("search.rerank")["pg_retrieve.scored"]
        == attrs("search.fuse")["pg_retrieve.candidates.out"]
    )
    assert attrs("search.expand_hits")["pg_retrieve.stage.reason"] == "unavailable"
    a = dict(top.attributes or {})
    assert a["pg_retrieve.collections"] == (COLL,)
    assert a["pg_retrieve.search.hits"] == tuple(h["chunk_id"] for h in body["hits"])
    assert a["pg_retrieve.search.lex_queries"] == n_lex
    assert len(str(a["pg_retrieve.config_hash"])) == 16
    texts = {q["text"] for q in body["queries"]["lex"] + body["queries"]["vec"]}
    for span in got:  # ids and numbers only by default (15.1)
        for value in (span.attributes or {}).values():
            items = value if isinstance(value, tuple) else (value,)
            assert not texts & {str(v) for v in items}, span.name


@pytest.mark.parametrize(
    "config_overrides",
    [{**stage_config(), "telemetry": {"capture_content": True}}],
)
def test_content_capture(
    client: TestClient,
    corpus: str,  # noqa: F811
    spans: InMemorySpanExporter,
) -> None:
    spans.clear()
    search(client, corpus, query="lifetime", lex=["charm lifetime"])
    (top,) = [s for s in spans.get_finished_spans() if s.name == "search"]
    a = dict(top.attributes or {})
    assert a["pg_retrieve.search.query"] == "lifetime"
    assert "charm lifetime" in tuple(a["pg_retrieve.search.lex_texts"])  # type: ignore[arg-type]


@pytest.mark.parametrize("rerank", [False, True])
def test_a_chunk_replaced_during_the_search_is_left_out(
    client: TestClient, corpus: str, monkeypatch: pytest.MonkeyPatch, rerank: bool  # noqa: F811
) -> None:  # fmt: skip
    before = search(client, corpus, query="lifetime quark", rerank=rerank).json()["hits"]
    gone = before[0]["chunk_id"]
    read = pipeline._rows

    async def replaced(conn: Any, candidates: Any) -> dict[int, Any]:
        await conn.execute("DELETE FROM chunks WHERE chunk_id = %s", (gone,))
        return await read(conn, candidates)

    monkeypatch.setattr(pipeline, "_rows", replaced)
    r = search(client, corpus, query="lifetime quark", rerank=rerank, limit=1)
    assert r.status_code == 200, r.text
    assert r.json()["stages"]["rerank"] == ("ok" if rerank else "off")
    assert [x["chunk_id"] for x in r.json()["hits"]] == [before[1]["chunk_id"]]  # moved up
