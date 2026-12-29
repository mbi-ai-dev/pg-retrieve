"""Content and payload hashes, as defined in pg-retrieve docs/spec.md section 9.2.

These functions are the ones the server uses. Deployment packages carry copies until
they depend on ``pg_retrieve.client``; keep the copies identical.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def normalise_text(text: str) -> str:
    """The text as the server stores it: line endings ``\\n`` only, no byte order mark."""
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


def content_hash(text: str) -> str:
    """The document ``version``: SHA-256 hex of the stored (normalised) text."""
    return hashlib.sha256(normalise_text(text).encode("utf-8")).hexdigest()


def canonical_json(value: Any) -> str:
    """Sorted keys, no whitespace, non-ASCII kept."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def payload_hash(
    metadata: dict[str, Any] | None,
    aliases: list[str] | None,
    pages: list[dict[str, int | None]] | None,
    source: dict[str, Any] | None,
) -> str:
    """The ``metadata_hash``: SHA-256 of the canonical JSON of the non-text payload."""
    body = canonical_json(
        {"aliases": aliases, "metadata": metadata, "pages": pages, "source": source}
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()
