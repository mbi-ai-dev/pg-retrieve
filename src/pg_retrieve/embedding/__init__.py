"""Embedding backends the service can call (docs/spec.md 1.6, 14.3).

The service holds one embedder per embedding model with an `endpoint`. An index's documents are
embedded by the server only when an available embedder exists for the index's model
with the fingerprint the index stored (10.3); otherwise a worker posts the vectors
(10.4). A model without an endpoint is filled by workers only and never built here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Protocol

from pg_retrieve.config import Config, read_secret
from pg_retrieve.embedding.errors import (
    EmbeddingError,
    InputTooLongError,
    PermanentEmbeddingError,
    RateLimitedError,
)

if TYPE_CHECKING:
    from pg_retrieve.embedding.openai import Endpoint


class Embedder(Protocol):
    fingerprint: str
    dimension: int
    batch_size: int
    max_input_tokens: int
    document_prefix: str
    query_prefix: str
    available: bool  # False after a failed start-up check (14.3)

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """One vector per text, in order. The caller has added the prefixes."""
        ...


def build(
    config: Config,
    env: Mapping[str, str] | None = None,
    endpoints: dict[str, Endpoint] | None = None,
) -> dict[str, Embedder]:
    """One embedder per embedding model with an endpoint, sharing a client per endpoint.

    `endpoints` collects the clients, so chat models can share them (`close_endpoints`).
    """
    from pg_retrieve.embedding.openai import OpenAIEmbedder

    shared = endpoints if endpoints is not None else {}
    out: dict[str, Embedder] = {}
    for name, spec in config.models.embedding.items():
        if spec.endpoint is None:  # filled by workers only (14.3)
            continue
        out[name] = OpenAIEmbedder(name, spec, endpoint(config, spec.endpoint, shared, env))
    return out


def endpoint(
    config: Config, name: str, endpoints: dict[str, Endpoint], env: Mapping[str, str] | None
) -> Endpoint:
    """The client of endpoint `name`, made once per `endpoints` dict."""
    from pg_retrieve.embedding.openai import Endpoint

    if name not in endpoints:
        cfg = config.models.endpoints[name]
        key = read_secret(cfg.api_key_secret, env) if cfg.api_key_secret else None
        endpoints[name] = Endpoint(name, cfg, key)
    return endpoints[name]


def paused_s(embedder: Embedder) -> float:
    """Seconds until the queue may call the model again after a 429; 0 without a pause."""
    backoff = getattr(embedder, "backoff", None)
    return backoff.remaining() if backoff is not None else 0.0


async def close(embedders: Mapping[str, Embedder]) -> None:
    """Close the HTTP clients of built embedders, each endpoint once."""
    seen = set()
    for e in embedders.values():
        ep = getattr(e, "endpoint", None)
        if ep is not None and id(ep) not in seen:
            seen.add(id(ep))
            await ep.aclose()


async def close_endpoints(endpoints: Mapping[str, Endpoint]) -> None:
    for ep in endpoints.values():
        await ep.aclose()


__all__ = [
    "Embedder",
    "EmbeddingError",
    "InputTooLongError",
    "PermanentEmbeddingError",
    "RateLimitedError",
    "build",
    "close",
    "close_endpoints",
    "endpoint",
    "paused_s",
]
