"""Page markers in Markdown to the `pages` map of a document (docs/spec.md 9.2, 10.7).

A marker is a whole line, `<!-- page: 12 -->` (starts PDF page 12) or `<!-- page-break -->`
(the next page, counted from `first_page`). One file uses one form. Marker lines are
removed from the text, and with a blank line on both sides one of the two blank lines
goes too; the offsets of the map refer to the text without markers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pg_retrieve.client.hashing import normalise_text
from pg_retrieve.documents.parse import split_frontmatter

_NUMBERED = re.compile(r"^[ \t]*<!--[ \t]*page:[ \t]*(\d+)[ \t]*-->[ \t]*$")
_BREAK = re.compile(r"^[ \t]*<!--[ \t]*page-break[ \t]*-->[ \t]*$")
_ANY = re.compile(r"^[ \t]*<!--[ \t]*page\b")


class MarkerError(ValueError):
    """A marker the convention does not allow; `line` counts from 1 in the given text."""

    def __init__(self, line: int, message: str) -> None:
        super().__init__(f"line {line}: {message}")
        self.line = line


@dataclass(frozen=True)
class Paged:
    text: str  # without marker lines
    pages: list[dict[str, int | None]] | None  # None when the text has no markers


def pages_from_markers(text: str, first_page: int = 1) -> Paged:
    """The text without page markers and its `pages` map.

    A page that holds no text (only blanks, or only the frontmatter) takes the number of
    the next marker instead of getting an entry of its own, so the map's offsets ascend.
    Raises `MarkerError` for mixed forms, a number that does not increase, an unparsable
    marker, or a `first_page` below 1.
    """
    if first_page < 1:
        raise MarkerError(1, f"first_page must be 1 or more, not {first_page}")
    text = normalise_text(text)
    body_start = split_frontmatter(text).body_start
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    length = 0  # characters in `out`
    # [page, start] entries; the frontmatter is never page content
    pages: list[list[int]] = [[first_page, 0]]
    form: str | None = None
    filled = False  # the current page holds text
    skip_blank = False
    pos = 0  # offset of the current line in `text`
    for number, line in enumerate(lines, start=1):
        at, pos = pos, pos + len(line)
        if skip_blank:
            skip_blank = False
            if not line.strip():
                continue
        content = line.rstrip("\n")
        if at < body_start or not _ANY.match(content):
            out.append(line)
            length += len(line)
            filled = filled or (at >= body_start and bool(content.strip()))
            continue
        numbered, brk = _NUMBERED.match(content), _BREAK.match(content)
        if numbered is None and brk is None:
            raise MarkerError(number, f"unparsable page marker {content.strip()!r}")
        this = "numbered" if numbered else "break"
        if form is not None and form != this:
            raise MarkerError(number, "numbered markers and page breaks are mixed")
        form = this
        last = pages[-1]
        page = int(numbered.group(1)) if numbered else last[0] + 1
        empty = not filled
        floor = (pages[-2][0] if len(pages) > 1 else 0) if empty else last[0]
        if page <= floor:
            raise MarkerError(number, f"page {page} does not follow page {floor}")
        if empty:
            last[0] = page
        else:
            pages.append([page, length])
            filled = False
        before = lines[number - 2] if number > 1 else None
        after = lines[number] if number < len(lines) else None
        if before is not None and after is not None and not before.strip() and not after.strip():
            skip_blank = True
    if form is None:
        return Paged(text, None)
    if len(pages) > 1 and not filled:
        pages.pop()  # a marker after the last text starts no page
    return Paged("".join(out), [{"page": p, "start": s} for p, s in pages])
