"""Expansion, rerank, the chat client and fusion options without a database (13.3, 13.6, 13.8)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from pg_retrieve.chat import Answer, ChatError, OpenAIChat
from pg_retrieve.config import (
    ChatModel,
    EmbeddingModel,
    EndpointConfig,
    ExpandConfig,
    Prompt,
    RerankConfig,
)
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder
from pg_retrieve.search import fusion
from pg_retrieve.search.expansion import Expander, ExpansionError, parse
from pg_retrieve.search.legs import Hit
from pg_retrieve.search.pipeline import _expand_prompt
from pg_retrieve.search.rerank import Candidate, Reranker, blend, cut_text, yes_probability
from pg_retrieve.search.scope import Target

PROMPT = Prompt(version=3, text="instructions")

# expansion -------------------------------------------------------------------------------


def test_parse_typed_lines() -> None:
    answer = (
        "Here you go:\nLEX: b lifetime\nlex: b lifetime\nlex:  B hadron lifetime \n"
        "lex: third\nvec: how long do b hadrons live\nhyde: B hadrons live 1.5 ps.\n"
        "vec:\nnote: ignored\n"
    )
    got = parse(answer, ExpandConfig())
    assert got.lex == ["b lifetime", "B hadron lifetime"]
    assert got.vec == ["how long do b hadrons live"]
    assert got.hyde is None  # off by default
    assert parse(answer, ExpandConfig(hyde=True)).hyde == "B hadrons live 1.5 ps."
    assert parse("lex: " + "x" * 1001 + "\nvec: ok", ExpandConfig()).lex == []
    with pytest.raises(ExpansionError):
        parse("I cannot help with that.", ExpandConfig())


class Scripted:
    """A chat model with fixed answers, counting its calls."""

    name = "small"

    def __init__(self, text: str = "", top: list[tuple[str, float]] | None = None) -> None:
        self.text = text
        self.top = top
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.delay = 0.0
        self.fail = False

    async def complete(self, system: str, user: str, **kw: Any) -> Answer:
        self.calls.append((system, user, kw))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise ChatError("down")
        return Answer(self.text, self.top)


def test_expander_caches_usable_answers() -> None:
    model = Scripted("lex: a\nvec: b")
    ex = Expander(10)
    got = asyncio.run(ex.expand(model, "p", PROMPT, "query", ExpandConfig()))
    assert (got.lex, got.vec) == (["a"], ["b"])
    asyncio.run(ex.expand(model, "p", PROMPT, "query", ExpandConfig(max_lex=0)))
    assert len(model.calls) == 1  # limits apply to the cached answer
    assert model.calls[0][:2] == ("instructions", "query")

    bad = Scripted("nothing typed")
    with pytest.raises(ExpansionError):
        asyncio.run(ex.expand(bad, "p", PROMPT, "other", ExpandConfig()))
    assert ("prompt", "small", "p", 3, "other") not in ex.cache
    slow = Scripted("lex: a")
    slow.delay = 0.2
    with pytest.raises(ExpansionError, match="timed out"):
        asyncio.run(ex.expand(slow, "p", PROMPT, "late", ExpandConfig(timeout_ms=20)))


def test_expand_prompt_from_profiles() -> None:
    prompts = {"expand_default": PROMPT, "expand_hep": PROMPT}

    def target(prompt: str | None) -> Target:
        profile = {"search": {"expand_prompt": prompt}} if prompt else {}
        return Target(1, "c", None, profile)  # type: ignore[arg-type]

    assert _expand_prompt(prompts, [target("expand_hep")] * 2, "expand_default") == "expand_hep"
    mixed = [target("expand_hep"), target(None)]
    assert _expand_prompt(prompts, mixed, "expand_default") == "expand_default"
    assert _expand_prompt(prompts, [target("unknown")], "expand_default") == "expand_default"
    assert _expand_prompt({}, [target(None)], "expand_default") is None


# rerank ----------------------------------------------------------------------------------


def test_yes_probability_sums_spellings() -> None:
    p = yes_probability([("Yes", -0.1), (" yes", -2.0), ("no", -3.0), ("Maybe", -1.0)])
    assert p is not None
    assert 0.95 < p < 1.0
    assert yes_probability([("yes", -0.5)]) == 1.0
    assert yes_probability([("<|channel|>", -0.1)]) is None
    assert yes_probability(None) is None


def test_cut_text() -> None:
    text = "First sentence. Second sentence here. Third one runs on and on"
    assert cut_text(text, 100) == text
    assert cut_text(text, 45) == "First sentence. Second sentence here."
    assert cut_text("word " * 20, 22) == "word word word word"
    assert cut_text("x" * 50, 10) == "x" * 10


def test_blend() -> None:
    cfg = RerankConfig()
    rrf = [0.04, 0.03, 0.02, 0.01]
    got = blend(rrf, [0.0, 1.0, 1.0, 1.0], cfg)
    assert got[0] == pytest.approx(0.75)  # rank 1: β 0.75
    assert got[1] == pytest.approx(0.25 + 0.75 * 0.75)
    assert blend(rrf, [0.1, 0.2, 0.3, 0.4], RerankConfig(blend="replace")) == [0.1, 0.2, 0.3, 0.4]
    weights = RerankConfig(position_weights=[(1, 0.5), (None, 0.0)])
    assert blend([1.0, 1.0], [0.0, 0.3], weights) == [0.5, 0.3]


def candidates(n: int) -> list[Candidate]:
    return [Candidate(f"c{i}", f"Doc {i} | Intro", f"text {i}") for i in range(n)]


def test_reranker_scores_and_caches() -> None:
    model = Scripted("Yes", [("Yes", -0.01), ("no", -5.0)])
    rr = Reranker(100)
    got = asyncio.run(rr.score(model, "r", PROMPT, "q", candidates(3), RerankConfig()))
    assert got.status == "ok"
    assert all(s is not None and s > 0.99 for s in got.scores)
    system, user, kw = model.calls[0]
    assert system == "instructions"
    assert user == "Query: q\n\nPassage:\nDoc 0 | Intro\ntext 0"
    assert kw == {"max_tokens": 1, "temperature": 0.0, "top_logprobs": 5}
    asyncio.run(rr.score(model, "r", PROMPT, "q", candidates(3), RerankConfig()))
    assert len(model.calls) == 3


def test_reranker_failures() -> None:
    cfg = RerankConfig(timeout_ms=50)
    no_logprobs = Scripted("yes", None)
    got = asyncio.run(Reranker(0).score(no_logprobs, "r", PROMPT, "q", candidates(2), cfg))
    assert (got.status, got.scores) == ("failed", [None, None])

    class Half(Scripted):
        async def complete(self, system: str, user: str, **kw: Any) -> Answer:
            if "text 1" in user:
                await asyncio.sleep(1)
            return Answer("yes", [("yes", -0.1)])

    got = asyncio.run(Reranker(0).score(Half(), "r", PROMPT, "q", candidates(2), cfg))
    assert (got.status, got.scores) == ("partial", [1.0, None])


# the chat client -------------------------------------------------------------------------


def test_openai_chat_request_and_logprobs() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        top = [{"token": "Yes", "logprob": -0.1}, {"token": "no", "logprob": -2.5}]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": "Yes"},
                        "logprobs": {"content": [{"token": "Yes", "top_logprobs": top}]},
                    }
                ]
            },
        )

    ep = Endpoint("gw", EndpointConfig(base_url="http://x/v1"), "k", httpx.MockTransport(handler))
    spec = ChatModel(
        backend="openai",
        endpoint="gw",
        model="gemma",
        max_tokens=64,
        extra_body={"chat_template_kwargs": {"enable_thinking": False}, "max_tokens": 999},
    )
    chat = OpenAIChat("small", spec, ep)
    got = asyncio.run(chat.complete("sys", "user", max_tokens=1, top_logprobs=5))
    assert got == Answer("Yes", [("Yes", -0.1), ("no", -2.5)])
    body = seen[0]
    assert body["model"] == "gemma"
    assert body["max_tokens"] == 1  # the call's value wins over extra_body
    assert body["chat_template_kwargs"] == {"enable_thinking": False}
    assert (body["logprobs"], body["top_logprobs"]) == (True, 5)
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "user"},
    ]
    plain = asyncio.run(chat.complete("sys", "user"))
    assert plain.top_logprobs is None
    assert "logprobs" not in seen[1]
    assert seen[1]["max_tokens"] == 64


def test_openai_chat_errors() -> None:
    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": []})

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    spec = ChatModel(backend="openai", endpoint="gw", model="m")
    for handler in (broken, down):
        ep = Endpoint("gw", EndpointConfig(base_url="http://x"), None, httpx.MockTransport(handler))
        with pytest.raises(ChatError):
            asyncio.run(OpenAIChat("m", spec, ep).complete("s", "u"))


# fusion options --------------------------------------------------------------------------


def hits(*ids: int, doc: int | None = None) -> list[Hit]:
    return [Hit(i, f"c{i}", doc if doc is not None else i, 1.0, rank) for rank, i in
            enumerate(ids, start=1)]  # fmt: skip


def test_leg_weights() -> None:
    lists = [
        fusion.RankedList("lex", "q", 1.0, hits(1, 2)),
        fusion.RankedList("vec", "q", 1.0, hits(2, 1)),
    ]
    plain = fusion.fuse(lists, 60)
    assert plain[0].rrf == pytest.approx(plain[1].rrf)
    lexy = fusion.fuse(lists, 60, leg_weights={"lex": 2.0, "vec": 1.0})
    assert [f.row_id for f in lexy] == [1, 2]
    assert lexy[0].rrf == pytest.approx(2 / 61 + 1 / 62)


def test_cut_with_protected_first() -> None:
    fused = fusion.fuse([fusion.RankedList("lex", "q", 1.0, hits(1, 2, 3, 4, 5))], 60)
    by_id = {f.row_id: f for f in fused}
    got = fusion.cut(fused, 3, 3, [by_id[4], by_id[2]])
    assert [f.row_id for f in got] == [4, 2, 1]
    same_doc = fusion.fuse([fusion.RankedList("lex", "q", 1.0, hits(1, 2, 3, doc=7))], 60)
    got = fusion.cut(same_doc, 2, 3, [same_doc[2]])
    assert [f.row_id for f in got] == [3, 1]  # the protected chunk counts for its document


# model spans (15.2, 15.3) ----------------------------------------------------------------


def traced_endpoint(
    handler: Any, capture: bool = False
) -> tuple[Endpoint, InMemorySpanExporter, TracerProvider]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    ep = Endpoint(
        "gw", EndpointConfig(base_url="http://models.example/v1"), None,
        httpx.MockTransport(handler),
    )  # fmt: skip
    ep.tracer = provider.get_tracer("test")
    ep.capture = capture
    return ep, exporter, provider


def test_chat_span_and_traceparent() -> None:
    headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        headers.append(request.headers.get("traceparent", ""))
        return httpx.Response(
            200,
            json={
                "model": "gemma-served",
                "choices": [{"message": {"content": "lex: a"}}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            },
        )

    ep, exporter, provider = traced_endpoint(handler)
    spec = ChatModel(backend="openai", endpoint="gw", model="gemma")
    with provider.get_tracer("test").start_as_current_span("search.expand") as parent:
        asyncio.run(OpenAIChat("small", spec, ep).complete("secret prompt", "secret query"))
    (span,) = [s for s in exporter.get_finished_spans() if s.name == "chat gemma"]
    a = dict(span.attributes or {})
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.provider.name"] == "openai"
    assert a["gen_ai.request.model"] == "gemma"
    assert a["gen_ai.response.model"] == "gemma-served"
    assert (a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (12, 3)
    assert a["server.address"] == "models.example"
    assert "gen_ai.input.messages" not in a  # capture is off
    assert span.parent is not None
    assert span.parent.span_id == parent.get_span_context().span_id
    trace_id = format(span.context.trace_id, "032x")
    span_id = format(span.context.span_id, "016x")
    (sent,) = headers
    assert sent.startswith(f"00-{trace_id}-{span_id}-")  # the chat span is the parent


def test_chat_span_capture_and_errors() -> None:
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"choices": [{"message": {"content": "yes"}}]})

    ep, exporter, _ = traced_endpoint(ok, capture=True)
    spec = ChatModel(backend="openai", endpoint="gw", model="m")
    asyncio.run(OpenAIChat("m", spec, ep).complete("sys", "user"))
    a = dict(exporter.get_finished_spans()[0].attributes or {})
    assert json.loads(str(a["gen_ai.input.messages"]))[1] == {"role": "user", "content": "user"}
    assert json.loads(str(a["gen_ai.output.messages"])) == [{"role": "assistant", "content": "yes"}]

    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    ep, exporter, _ = traced_endpoint(down)
    with pytest.raises(ChatError):
        asyncio.run(OpenAIChat("m", spec, ep).complete("s", "u"))
    (span,) = exporter.get_finished_spans()
    assert (span.attributes or {})["error.type"] == "ChatError"
    assert span.status.status_code.name == "ERROR"
    assert not span.events  # no exception text recorded


def test_embeddings_span() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        n = len(json.loads(request.content)["input"])
        data = [{"index": i, "embedding": [1.0, 0.0]} for i in range(n)]
        return httpx.Response(200, json={"data": data, "usage": {"prompt_tokens": 7}})

    ep, exporter, _ = traced_endpoint(handler)
    spec = EmbeddingModel(
        backend="openai", endpoint="gw", model="emb", repository="r", revision="1",
        dimension=2, max_input_tokens=10,
    )  # fmt: skip
    asyncio.run(OpenAIEmbedder("e", spec, ep).embed(["a", "b", "c"]))
    (span,) = exporter.get_finished_spans()
    assert span.name == "embeddings emb"
    a = dict(span.attributes or {})
    assert (a["pg_retrieve.batch_size"], a["gen_ai.usage.input_tokens"]) == (3, 7)
