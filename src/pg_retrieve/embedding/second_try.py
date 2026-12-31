"""The second try for the embedding of a query (docs/spec.md 14.3).

Single calls to a shared endpoint may hang for seconds while others are answered at once.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from pg_retrieve.embedding import Embedder
from pg_retrieve.embedding.errors import PermanentEmbeddingError


async def embed_query(
    embedder: Embedder, texts: Sequence[str], after_s: float | None
) -> list[list[float]]:
    """The first answer, from a second call too when there is none after `after_s`."""
    if after_s is None:
        return await embedder.embed(texts)
    calls = [asyncio.create_task(embedder.embed(texts))]
    try:
        done, pending = await asyncio.wait(calls, timeout=after_s)
        if not done and _has_room(embedder):
            calls.append(asyncio.create_task(embedder.embed(texts)))
            pending.add(calls[-1])
        while True:
            for call in done:
                error = call.exception()
                if error is None:
                    return call.result()
                if not pending or isinstance(error, PermanentEmbeddingError):
                    raise error
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)


def _has_room(embedder: Embedder) -> bool:
    endpoint = getattr(embedder, "endpoint", None)
    return endpoint is None or not endpoint.limit.locked()
