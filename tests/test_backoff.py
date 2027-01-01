"""The pause of indexing after HTTP 429 (docs/spec.md 10.3, 14.3)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import h, rebuild
from test_indexes_api import (  # noqa: F401
    BASE,
    COLL,
    FakeEmbedder,
    config_overrides,
    db,
    embedders,
    fake,
    put,
    state,
    writer,
)

from pg_retrieve.config import EmbeddingModel, EndpointConfig
from pg_retrieve.embedding import RateLimitedError, paused_s
from pg_retrieve.embedding.backoff import LONGEST_ASKED_S, SPREAD, Backoff, retry_after
from pg_retrieve.embedding.openai import Endpoint, OpenAIEmbedder
from pg_retrieve.embedding.turns import background
from pg_retrieve.indexes import queue


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def near(seconds: float, base: float) -> bool:
    return base <= seconds <= base * (1 + SPREAD) + 1e-6


def test_pauses_double_up_to_the_most_and_start_again() -> None:
    clock = Clock()
    b = Backoff(10, 60, clock)
    assert b.remaining() == 0
    for wait in (10, 20, 40, 60, 60):
        assert b.refused(clock.now, None)
        assert near(b.remaining(), wait)
        clock.now += b.remaining()
        assert b.remaining() == 0
    b.accepted(clock.now)
    assert b.refused(clock.now, None)
    assert near(b.remaining(), 10)


def test_calls_already_sent_do_not_double_the_pause() -> None:
    clock = Clock()
    b = Backoff(10, 60, clock)
    sent = clock.now
    clock.now += 1
    assert b.refused(sent, None)
    first = b.remaining()
    assert not b.refused(sent, None)
    assert b.remaining() == first
    assert b.refusals == 1
    assert not b.refused(sent, 45)  # but the endpoint may ask for more
    assert near(b.remaining(), 45)
    b.accepted(sent)  # an answer from before the pause does not end the series
    assert b.refusals == 1


def test_the_endpoint_may_ask_for_a_longer_pause() -> None:
    clock = Clock()
    b = Backoff(10, 60, clock)
    b.refused(clock.now, 120)  # longer than the configured most
    assert near(b.remaining(), 120)
    b = Backoff(10, 60, clock)
    b.refused(clock.now, 1)  # never shorter than the own pause
    assert near(b.remaining(), 10)
    b = Backoff(10, 60, clock)
    b.refused(clock.now, 1e9)
    assert near(b.remaining(), LONGEST_ASKED_S)


def test_retry_after_is_a_number_or_a_date() -> None:
    assert retry_after("7") == 7
    assert retry_after(" 7 ") == 7
    later = retry_after(format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True))
    assert later is not None
    assert 85 < later <= 90
    assert retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0
    for bad in (None, "", "soon", "-5", "1.5e3"):
        assert retry_after(bad) is None


SPEC = EmbeddingModel.model_validate(
    {
        "endpoint": "gw", "model": "m", "repository": "t/m", "revision": "1", "dimension": 1,
        "max_input_tokens": 100,
    }
)  # fmt: skip


def test_only_indexing_waits_after_a_refusal() -> None:
    async def body() -> None:
        statuses = [429]
        calls = 0

        async def handle(r: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            status = statuses.pop(0) if statuses else 200
            data = [{"index": 0, "embedding": [1.0]}]
            return httpx.Response(status, json={"data": data}, headers={"Retry-After": "30"})

        cfg = EndpointConfig.model_validate(
            {"base_url": "http://gw/v1", "background": {"quiet_ms": 0}}
        )
        e = OpenAIEmbedder("m", SPEC, Endpoint("gw", cfg, None, httpx.MockTransport(handle)))

        async def index() -> None:
            with background():
                await e.embed(["d"])

        # the second waits for its turn while the first is refused, and is not sent
        got = await asyncio.gather(index(), index(), return_exceptions=True)
        assert [type(x) for x in got] == [RateLimitedError, RateLimitedError]
        assert calls == 1
        assert 29 < paused_s(e) <= 30 * (1 + SPREAD)
        assert await e.embed(["q"]) == [[1.0]]  # a search is sent all the same
        assert e.backoff.refusals == 1  # and its answer does not end the series
        e.backoff.until = 0
        await index()
        assert e.backoff.refusals == 0

    asyncio.run(body())


def test_a_refused_search_pauses_indexing() -> None:
    async def body() -> None:
        cfg = EndpointConfig(base_url="http://gw/v1")
        transport = httpx.MockTransport(lambda r: httpx.Response(429))
        e = OpenAIEmbedder("m", SPEC, Endpoint("gw", cfg, None, transport))
        with pytest.raises(RateLimitedError):
            await e.embed(["q"])
        assert 9 < paused_s(e) <= 10 * (1 + SPREAD)

    asyncio.run(body())


@pytest.mark.db
def test_refused_documents_keep_their_attempts(
    client: TestClient,
    writer: str,  # noqa: F811
    root: str,
    fake: FakeEmbedder,  # noqa: F811
    db: psycopg.Connection,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rebuild(client, root, COLL, embedding="fake")
    put(client, writer, "one")
    svc = client.app.state.service  # type: ignore[attr-defined]
    clock = Clock()
    backoff = Backoff(10, 60, clock)
    monkeypatch.setattr(fake, "backoff", backoff, raising=False)
    embed = fake.embed
    refused = 0

    async def refuse(texts: Sequence[str]) -> list[list[float]]:
        nonlocal refused
        if backoff.remaining():  # as the client does: not sent
            raise RateLimitedError("paused")
        refused += 1
        backoff.refused(clock.now, None)
        raise RateLimitedError("HTTP 429")

    monkeypatch.setattr(fake, "embed", refuse)

    def once() -> bool:
        assert client.portal is not None
        out: bool = client.portal.call(queue.work_once, svc.pool, svc.config, svc.embedders)
        return out

    row = "SELECT queued, lease_until, attempts, error FROM document_index_state"
    for n in range(1, svc.config.ingest.max_attempts + 3):  # more often than attempts allow
        assert once()
        assert refused == n
        assert db.execute(row).fetchone() == (True, None, 0, None)
        assert state(db, "one")["state"] == "lexical"
        assert not once()  # nothing to do during the pause
        clock.now += backoff.remaining()

    backoff.refused(clock.now, None)
    got = client.get(f"{BASE}/index", headers=h(root)).json()
    assert got["embedding_paused_s"] == round(backoff.remaining(), 1) > 0
    before = refused
    put(client, writer, "two")
    rebuild(client, root, COLL, normaliser="physics", lexicon="physics@latest")
    assert state(db, "two")["state"] == "pending"
    assert once()  # rebuilding the lexical data needs no model
    assert once()
    assert {state(db, d)["state"] for d in ("one", "two")} == {"lexical"}
    assert not once()
    assert refused == before

    clock.now += backoff.remaining()
    monkeypatch.setattr(fake, "embed", embed)
    while once():
        pass
    assert [state(db, d)["state"] for d in ("one", "two")] == ["ready", "ready"]
