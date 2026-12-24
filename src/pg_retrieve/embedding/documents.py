"""Embedding document inputs, some of which may be too long (docs/spec.md 12.8).

Shared by the service's queue, the worker and the compatibility check. A chunk's size is
limited in characters, a model's input in tokens, and dense tables or poor scans need
far more tokens per character than prose.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from pg_retrieve.embedding import Embedder
from pg_retrieve.embedding.errors import InputTooLongError, PermanentEmbeddingError

KEEP = 0.8
"""The part of a too long input that is tried next."""


@dataclass(frozen=True)
class Embedded:
    vector: list[float]
    sent: str  # the input the vector was made from
    truncated: bool


async def embed_documents(embedder: Embedder, texts: Sequence[str]) -> list[Embedded]:
    """One result per text, in order. An input the endpoint refuses as too long is cut at
    its end until it is accepted; the others are sent as they are."""
    try:
        vectors = await embedder.embed(texts)
    except InputTooLongError:
        if len(texts) > 1:  # the endpoint refuses the whole request: find the input
            half = len(texts) // 2
            return [
                *await embed_documents(embedder, texts[:half]),
                *await embed_documents(embedder, texts[half:]),
            ]
        return [await _shortened(embedder, texts[0])]
    if len(vectors) != len(texts):
        raise PermanentEmbeddingError(f"{len(vectors)} vectors for {len(texts)} inputs")
    return [Embedded(v, t, False) for v, t in zip(vectors, texts, strict=True)]


async def _shortened(embedder: Embedder, text: str) -> Embedded:
    limit = embedder.max_input_tokens
    # two characters per token is dense text already, so a very long input starts there
    size = min(int(len(text) * KEEP), 2 * limit)
    while True:
        try:
            return Embedded((await embedder.embed([text[:size]]))[0], text[:size], True)
        except InputTooLongError:
            # a character is at most four tokens (its UTF-8 bytes), so length is not the
            # reason once an input this short is refused
            if size * 4 <= limit:
                raise
            size = int(size * KEEP)
