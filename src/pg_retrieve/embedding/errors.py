"""Errors of the embedding backends (docs/spec.md 10.3)."""

from __future__ import annotations


class EmbeddingError(RuntimeError):
    """The endpoint refused, timed out or was unreachable: a retry may help."""


class RateLimitedError(EmbeddingError):
    """The endpoint refused with HTTP 429, or a pause after that is not over (14.3)."""


class PermanentEmbeddingError(EmbeddingError):
    """The request or the model's output is unusable: no retry helps (10.3)."""


class InputTooLongError(PermanentEmbeddingError):
    """An input has more tokens than the model takes; a shorter one may pass (12.8)."""
