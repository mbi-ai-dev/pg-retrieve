"""Searches before indexing at a model endpoint (docs/spec.md 14.3).

The endpoint, not this service, is where calls queue up. So the queue's calls keep out of
the way of the searches': few at a time, small, and only when no search needs the endpoint.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from pg_retrieve.config import BackgroundConfig


class Job:
    """What the calls of one piece of background work took, without their waiting."""

    def __init__(self) -> None:
        self.longest = 0.0  # seconds, of a single call

    def took(self, seconds: float) -> None:
        self.longest = max(self.longest, seconds)


_job: ContextVar[Job | None] = ContextVar("pg_retrieve_background_job", default=None)


@contextmanager
def background() -> Iterator[Job]:
    """Model calls made inside, by this task, give way to all others."""
    job = Job()
    token = _job.set(job)
    try:
        yield job
    finally:
        _job.reset(token)


def current_job() -> Job | None:
    """The background work this call belongs to; None for a call of the `query` class."""
    return _job.get()


class Turns:
    """Who may call one endpoint now, in this process."""

    def __init__(self, cfg: BackgroundConfig) -> None:
        self.cfg = cfg
        self.queries = 0  # in flight or waiting for the endpoint's limit
        self.last_query = -math.inf  # when the last one ended
        self.idle = asyncio.Event()
        self.idle.set()
        self.slots = asyncio.Semaphore(cfg.max_concurrency)

    @asynccontextmanager
    async def take(self, job: Job | None) -> AsyncIterator[None]:
        if job is None:
            self.queries += 1
            self.idle.clear()
            try:
                yield
            finally:
                self.queries -= 1
                self.last_query = time.monotonic()
                if not self.queries:
                    self.idle.set()
        else:
            async with self.slots:
                await self._quiet()
                yield

    async def _quiet(self) -> None:
        """Until no query has needed the endpoint for `quiet_ms`, at most `max_wait_ms`.

        The wait counts from here, when this call is the next one, so steady searching
        lets one call per slot through each time, not all that have queued up."""
        deadline = time.monotonic() + self.cfg.max_wait_ms / 1000
        while (now := time.monotonic()) < deadline:
            if self.queries:
                try:
                    await asyncio.wait_for(self.idle.wait(), deadline - now)
                except TimeoutError:
                    return
                continue
            quiet = self.last_query + self.cfg.quiet_ms / 1000
            if now >= quiet:
                return
            await asyncio.sleep(min(quiet, deadline) - now)


class Pace:
    """How many texts a background call takes, so that it stays near `target_ms`."""

    def __init__(self, target_ms: int, most: int) -> None:
        self.target = target_ms / 1000
        self.most = most
        self.size = 1

    def done(self, texts: int, seconds: float) -> None:
        if seconds > self.target:
            self.slower(texts)
        elif texts >= self.size and seconds < self.target / 2:
            # a smaller call than allowed says nothing about a larger one
            self.size = min(self.size * 2, self.most)

    def slower(self, texts: int) -> None:
        self.size = max(1, min(self.size, texts) // 2)
