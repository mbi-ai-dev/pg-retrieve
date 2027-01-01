"""The `openai` embedding backend: any OpenAI-compatible `/embeddings` route (14.3).

One HTTP client and one concurrency limit per endpoint, shared by its models. The
client adds no prefixes; callers do (CLAUDE.md "Task prompts").
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import httpx
from opentelemetry import propagate, trace
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

from pg_retrieve.config import EmbeddingModel, EndpointConfig
from pg_retrieve.embedding.backoff import Backoff, retry_after
from pg_retrieve.embedding.errors import (
    EmbeddingError,
    InputTooLongError,
    PermanentEmbeddingError,
    RateLimitedError,
)
from pg_retrieve.embedding.turns import Turns, current_job

log = logging.getLogger("pg_retrieve.embedding")

CHECK_TEXT = "pg-retrieve start-up check"
USER_AGENT = "pg-retrieve"
TOO_LONG = (
    "context length",  # vLLM's message
    "context_length_exceeded",  # OpenAI's code
    "contextwindowexceeded",  # LiteLLM's exception
    "exceed_context_size",  # llama-server's type
)
"""How servers name an input over the model's limit; there is no common code."""


class Endpoint:
    """An HTTP client for one endpoint, with its limit on requests in flight."""

    def __init__(
        self,
        name: str,
        cfg: EndpointConfig,
        api_key: str | None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"User-Agent": USER_AGENT}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        self.name = name
        self.client = httpx.AsyncClient(
            base_url=cfg.base_url.rstrip("/") + "/",
            headers=headers,
            timeout=cfg.timeout_ms / 1000,
            transport=transport,
        )
        self.limit = asyncio.Semaphore(cfg.max_concurrency)
        self.turns = Turns(cfg.background)  # searches before indexing (14.3)
        self.host = httpx.URL(cfg.base_url).host
        self.tracer: trace.Tracer = trace.NoOpTracer()  # the service sets its own (15.3)
        self.capture = False  # telemetry.capture_content (15.5)

    @contextmanager
    def model_span(self, operation: str, model: str) -> Iterator[Span]:
        """A GenAI client span for one model call (15.3); ids and numbers only."""
        with self.tracer.start_as_current_span(
            f"{operation} {model}",
            kind=SpanKind.CLIENT,
            record_exception=False,  # messages may quote the endpoint's answer
            set_status_on_exception=False,
        ) as span:
            span.set_attribute("gen_ai.operation.name", operation)
            span.set_attribute("gen_ai.provider.name", "openai")
            span.set_attribute("gen_ai.request.model", model)
            span.set_attribute("pg_retrieve.background", current_job() is not None)
            if self.host:
                span.set_attribute("server.address", self.host)
            try:
                yield span
            except Exception as exc:
                span.set_attribute("error.type", type(exc).__name__)
                span.set_status(Status(StatusCode.ERROR))
                raise

    async def post(self, path: str, body: dict[str, Any], backoff: Backoff | None = None) -> Any:
        """`backoff` is told of refusals, and holds back the queue's calls (14.3)."""
        return await self._send("POST", path, body, backoff)

    async def get(self, path: str) -> Any:
        return await self._send("GET", path, None)

    async def _send(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None,
        backoff: Backoff | None = None,
    ) -> Any:
        headers: dict[str, str] = {}
        propagate.inject(headers)  # the model span's trace context (15.2)
        job = current_job()
        async with self.turns.take(job), self.limit:
            # only now: a call before this one may have been refused while it waited
            if job is not None and backoff is not None and backoff.remaining():
                raise RateLimitedError(f"{self.name}: paused after HTTP 429")
            start = time.monotonic()
            try:
                r = await self.client.request(method, path, json=body, headers=headers)
            except httpx.TimeoutException as exc:
                raise EmbeddingError(f"{self.name}: timed out") from exc
            except httpx.HTTPError as exc:
                raise EmbeddingError(f"{self.name}: {type(exc).__name__}") from exc
            finally:
                if job is not None:
                    job.took(time.monotonic() - start)
        if r.status_code == 429:
            if backoff is not None and backoff.refused(
                start, retry_after(r.headers.get("Retry-After"))
            ):
                log.warning(
                    "the endpoint refused a call with HTTP 429; indexing pauses",
                    extra={
                        "endpoint": self.name,
                        "pause_s": round(backoff.remaining(), 1),
                        "refusals": backoff.refusals,
                    },
                )
            raise RateLimitedError(f"{self.name}: HTTP 429")
        if job is not None and backoff is not None and r.status_code < 400:
            backoff.accepted(start)
        if r.status_code >= 500:
            raise EmbeddingError(f"{self.name}: HTTP {r.status_code}")
        if r.status_code >= 400:
            # the request itself is wrong (unknown model, input too long): no retry helps
            if r.status_code in (400, 413) and any(s in r.text.lower() for s in TOO_LONG):
                raise InputTooLongError(f"{self.name}: HTTP {r.status_code}: {_brief(r)}")
            raise PermanentEmbeddingError(f"{self.name}: HTTP {r.status_code}: {_brief(r)}")
        try:
            return r.json()
        except ValueError as exc:
            raise EmbeddingError(f"{self.name}: the response is not JSON") from exc

    async def aclose(self) -> None:
        await self.client.aclose()


def _brief(r: httpx.Response) -> str:
    """The endpoint's error message, short; never the request, which holds content."""
    try:
        err = r.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        return str(msg)[:200]
    except (ValueError, AttributeError):
        return r.text[:200]


class OpenAIEmbedder:
    def __init__(self, name: str, spec: EmbeddingModel, endpoint: Endpoint) -> None:
        self.name = name
        self.spec = spec
        self.endpoint = endpoint
        self.fingerprint = spec.fingerprint
        self.dimension = spec.dimension
        self.batch_size = spec.batch_size
        self.max_input_tokens = spec.max_input_tokens
        self.document_prefix = spec.document_prefix
        self.query_prefix = spec.query_prefix
        cfg = endpoint.turns.cfg
        self.backoff = Backoff(cfg.pause_ms / 1000, cfg.pause_max_ms / 1000)
        self.available = True
        self.status = "unchecked"

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        with self.endpoint.model_span("embeddings", self.spec.model) as span:
            span.set_attribute("pg_retrieve.batch_size", len(texts))
            out = await self.endpoint.post(
                "embeddings",
                {"model": self.spec.model, "input": list(texts), "encoding_format": "float"},
                self.backoff,
            )
            record_usage(span, out)
            return self._vectors(out, texts)

    def _vectors(self, out: Any, texts: Sequence[str]) -> list[list[float]]:
        try:
            data = sorted(out["data"], key=lambda d: d["index"])
            vectors = [[float(x) for x in d["embedding"]] for d in data]
        except (KeyError, TypeError, ValueError) as exc:
            raise PermanentEmbeddingError(f"{self.name}: unexpected response shape") from exc
        if len(vectors) != len(texts):
            raise PermanentEmbeddingError(
                f"{self.name}: {len(vectors)} vectors for {len(texts)} inputs"
            )
        for v in vectors:
            if len(v) != self.dimension:
                raise PermanentEmbeddingError(
                    f"{self.name}: a vector of {len(v)} dimensions, configured {self.dimension}"
                )
        return [_unit(v) for v in vectors] if self.spec.normalise else vectors

    async def check(self) -> None:
        """The start-up checks of 14.3: listed by the endpoint, and the dimension."""
        try:
            listed = await self.endpoint.get("models")
            ids = {m.get("id") for m in listed.get("data", []) if isinstance(m, dict)}
        except (EmbeddingError, AttributeError):
            ids = None
        try:
            await self.embed([CHECK_TEXT])
        except PermanentEmbeddingError as exc:
            self.available = False
            self.status = f"degraded: {exc}"
            return
        except EmbeddingError as exc:
            self.status = f"degraded: unreachable ({exc})"  # a warning only (14.3)
            return
        if ids is not None and self.spec.model not in ids:
            self.status = "degraded: not listed by GET /models"
            return
        self.status = "ok"


def record_usage(span: Span, out: Any) -> None:
    """The response model and token counts, when the endpoint reports them."""
    if not isinstance(out, dict):
        return
    if isinstance(out.get("model"), str):
        span.set_attribute("gen_ai.response.model", out["model"])
    usage = out.get("usage")
    if isinstance(usage, dict):
        for key, attr in (
            ("prompt_tokens", "gen_ai.usage.input_tokens"),
            ("completion_tokens", "gen_ai.usage.output_tokens"),
        ):
            if isinstance(usage.get(key), int):
                span.set_attribute(attr, usage[key])


def _unit(v: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in v))
    return v if norm == 0 else [x / norm for x in v]
