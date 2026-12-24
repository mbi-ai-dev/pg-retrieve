"""Who receives how much of a document's text (docs/spec.md 1.13).

The one place that decides. Stored text comes out of the database as `StoredText`, which
no response can serialise: a handler gets text to return only from a `Release`, made for
the caller, their role and the document. Code that forgets to ask fails, it never leaks.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from pg_retrieve.auth.model import Caller, Role
from pg_retrieve.config import RestrictedText


class StoredText:
    """Document or chunk text on its way through the service."""

    __slots__ = ("_text",)  # no __dict__, so that no JSON encoder finds the text either

    def __init__(self, text: str) -> None:
        self._text = text

    def __repr__(self) -> str:
        return "<stored text>"

    def internal(self) -> str:
        """The text for work inside the service (positions, rerank), never for a response."""
        return self._text


@dataclass(frozen=True)
class Release:
    """What one caller receives of one document."""

    limited: bool
    marks: dict[str, Any]  # `rights` and `text_limited`; empty while the feature is off
    snippet_chars: int

    def full(self, text: StoredText) -> str | None:
        return None if self.limited else text.internal()

    def snippet(
        self,
        text: StoredText,
        line_start: int,
        width: int,
        phrases: Sequence[str] = (),
        terms: Sequence[str] = (),
    ) -> dict[str, Any]:
        width = min(width, self.snippet_chars) if self.limited else width
        out, lines = cut_snippet(text.internal(), line_start, phrases, terms, width)
        return {"text": out, "lines": lines}


def release(
    cfg: RestrictedText, who: Caller, role: Role, fields: Mapping[str, Any] | None
) -> Release:
    """`role` is the caller's effective role on the collection, `fields` the document's
    declared fields: an undeclared or missing value means restricted."""
    if not cfg.enabled:
        return Release(False, {}, cfg.snippet_chars)
    rights = (fields or {}).get(cfg.field)
    is_open = isinstance(rights, str) and rights in (cfg.open or ())
    limited = not (is_open or who.reads_full_text or role >= Role.WRITE)
    return Release(limited, {"rights": rights, "text_limited": limited}, cfg.snippet_chars)


def cut_snippet(
    text: str, line_start: int, phrases: Sequence[str], terms: Sequence[str], width: int
) -> tuple[str, list[int]]:
    """Up to `width` characters around the first phrase, else the first term (13.9)."""
    low = text.lower()
    at, size = -1, 0
    for group in (phrases, terms):
        found = [(i, len(w)) for w in group if (i := low.find(w.lower())) >= 0]
        if found:
            at, size = min(found)
            break
    if len(text) <= width:
        start, end = 0, len(text)
    else:
        start = 0 if at < 0 else max(0, at + size // 2 - width // 2)
        end = min(len(text), start + width)
        start = max(0, end - width)
        if start > 0 and not text[start - 1].isspace():  # cut at word boundaries
            nxt = min((i for i in (text.find(" ", start, end), text.find("\n", start, end))
                       if i >= 0), default=-1)  # fmt: skip
            start = nxt + 1 if nxt >= 0 else start
        if end < len(text) and not text[end].isspace():
            prev = max(text.rfind(" ", start, end), text.rfind("\n", start, end))
            end = prev if prev > start else end
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    first = line_start + text.count("\n", 0, start)
    return text[start:end], [first, first + text.count("\n", start, end)]
