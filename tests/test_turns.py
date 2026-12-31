"""Searches before indexing at a model endpoint (docs/spec.md 14.3)."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable

import httpx
import pytest

from pg_retrieve.config import EmbeddingModel, EndpointConfig
from pg_retrieve.embedding import EmbeddingError, PermanentEmbeddingError
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder
from pg_retrieve.embedding.second_try import embed_query
from pg_retrieve.embedding.turns import Pace, background

SPEC = EmbeddingModel.model_validate(
    {
        "endpoint": "gw",
        "model": "m",
        "repository": "t/m",
        "revision": "1",
        "dimension": 1,
        "max_input_tokens": 100,
    }
)


class Server:
    """Answers when told to; `log` has the starts and ends of the calls by their text."""

    def __init__(
        self, max_concurrency: int = 8, background: dict[str, int] | None = None, **bg: int
    ) -> None:
        self.log: list[str] = []
        self.answer: Callable[[str], Awaitable[int]] = self._at_once
        cfg = EndpointConfig.model_validate(
            {
                "base_url": "http://gw/v1",
                "max_concurrency": max_concurrency,
                "background": {**(background or {}), **bg},
            }
        )
        self.endpoint = Endpoint("gw", cfg, None, transport=httpx.MockTransport(self._handle))
        self.embedder = OpenAIEmbedder("m", SPEC, self.endpoint)

    async def _at_once(self, text: str) -> int:
        return 200

    async def _handle(self, r: httpx.Request) -> httpx.Response:
        texts = json.loads(r.content)["input"]
        self.log.append(f"+{texts[0]}")
        status = await self.answer(texts[0])
        self.log.append(f"-{texts[0]}")
        data = [{"index": i, "embedding": [1.0]} for i in range(len(texts))]
        return httpx.Response(status, json={"data": data})

    async def index(self, text: str) -> float:
        with background() as job:
            await self.embedder.embed([text])
        return job.longest


async def takes(seconds: float) -> int:
    await asyncio.sleep(seconds)
    return 200


def test_indexing_waits_for_the_search_and_a_quiet_time() -> None:
    async def body() -> None:
        s = Server(quiet_ms=100)
        s.answer = lambda t: takes(0.05)
        search = asyncio.create_task(s.embedder.embed(["q"]))
        await asyncio.sleep(0.01)
        start = time.monotonic()
        call = await s.index("d")
        assert time.monotonic() - start >= 0.18  # the query's rest, the quiet, the call
        assert call < 0.12  # what the pace sees is the call without its waiting
        await search
        assert s.log == ["+q", "-q", "+d", "-d"]

    asyncio.run(body())


def test_a_search_does_not_wait_for_waiting_indexing() -> None:
    async def body() -> None:
        s = Server(quiet_ms=10_000)
        await s.embedder.embed(["q1"])
        waiting = asyncio.create_task(s.index("d"))
        await asyncio.sleep(0.01)
        await asyncio.wait_for(s.embedder.embed(["q2"]), 1)
        assert s.log == ["+q1", "-q1", "+q2", "-q2"]
        waiting.cancel()

    asyncio.run(body())


def test_steady_searching_does_not_stop_indexing() -> None:
    async def body() -> None:
        s = Server(quiet_ms=10_000, max_wait_ms=100)
        hang = asyncio.Event()

        async def answer(text: str) -> int:
            if text == "q":
                await hang.wait()
            return 200

        s.answer = answer
        search = asyncio.create_task(s.embedder.embed(["q"]))
        await asyncio.sleep(0.01)
        start = time.monotonic()
        await asyncio.gather(*(s.index(f"d{i}") for i in range(3)))
        # each waits its own time as the next in line, so they do not come all at once
        assert 0.29 <= time.monotonic() - start < 5
        hang.set()
        await search

    asyncio.run(body())


@pytest.mark.parametrize("most", [1, 2])
def test_few_indexing_calls_at_a_time(most: int) -> None:
    async def body() -> None:
        s = Server(background={"max_concurrency": most})
        now = peak = 0

        async def answer(text: str) -> int:
            nonlocal now, peak
            now += 1
            peak = max(peak, now)
            await asyncio.sleep(0.01)
            now -= 1
            return 200

        s.answer = answer
        await asyncio.gather(*(s.index(f"d{i}") for i in range(6)))
        assert peak == most

    asyncio.run(body())


def test_a_failed_or_cancelled_search_lets_indexing_go_on() -> None:
    async def body() -> None:
        s = Server(quiet_ms=0)

        async def answer(text: str) -> int:
            return await takes(60) if text == "hangs" else (500 if text == "fails" else 200)

        s.answer = answer
        with pytest.raises(EmbeddingError):
            await s.embedder.embed(["fails"])
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(s.embedder.embed(["hangs"]), 0.02)
        await asyncio.wait_for(s.index("d"), 1)

    asyncio.run(body())


def test_the_pace_follows_the_endpoint() -> None:
    p = Pace(1000, 8)
    assert p.size == 1
    for size in (2, 4, 8, 8):
        p.done(p.size, 0.1)
        assert p.size == size
    p.done(8, 0.7)  # near the target: stay
    assert p.size == 8
    p.done(8, 1.5)
    assert p.size == 4
    p.done(1, 0.1)  # a short document says nothing about a batch of four
    assert p.size == 4
    p.slower(4)
    p.slower(2)
    p.slower(1)
    assert p.size == 1
    p = Pace(1000, 8)
    p.size = 8
    p.done(2, 3.0)  # two were too many already
    assert p.size == 1


def hanging(first: float, second: float | int) -> tuple[Server, list[int]]:
    s = Server()
    calls: list[int] = []

    async def answer(text: str) -> int:
        calls.append(1)
        if len(calls) == 1:
            return await takes(first)
        return second if isinstance(second, int) else await takes(second)

    s.answer = answer
    return s, calls


def test_a_hanging_query_is_sent_once_more() -> None:
    async def body(first: float, second: float | int, after: float | None) -> tuple[float, int]:
        s, calls = hanging(first, second)
        start = time.monotonic()
        assert await embed_query(s.embedder, ["q"], after) == [[1.0]]
        assert not s.endpoint.turns.queries  # nothing is left running
        return time.monotonic() - start, len(calls)

    took, n = asyncio.run(body(30, 0.0, 0.05))
    assert took < 5
    assert n == 2
    assert asyncio.run(body(0.0, 0.0, 0.5))[1] == 1  # a quick answer needs no second try
    assert asyncio.run(body(0.1, 0.0, None))[1] == 1  # switched off
    took, n = asyncio.run(body(0.2, 500, 0.05))  # the second fails, the first still counts
    assert took >= 0.19
    assert n == 2


def test_no_second_try_without_room_or_after_a_final_error() -> None:
    async def full() -> None:
        s = Server(max_concurrency=1)
        s.answer = lambda t: takes(0.1)
        await embed_query(s.embedder, ["q"], 0.02)
        assert s.log == ["+q", "-q"]

    async def refused() -> None:
        s, calls = hanging(30, 400)
        with pytest.raises(PermanentEmbeddingError):
            await asyncio.wait_for(embed_query(s.embedder, ["q"], 0.02), 5)
        assert len(calls) == 2

    asyncio.run(full())
    asyncio.run(refused())


def test_both_tries_failing_is_an_error() -> None:
    async def body() -> None:
        s = Server()

        async def answer(text: str) -> int:
            await asyncio.sleep(0.05)
            return 503

        s.answer = answer
        with pytest.raises(EmbeddingError):
            await embed_query(s.embedder, ["q"], 0.02)

    asyncio.run(body())
