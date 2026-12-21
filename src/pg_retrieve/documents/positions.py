"""Lines and pages of character offsets in one stored text (docs/spec.md 4.6, 9.2).

A `pages` entry may have `"page": None`, an unknown stretch: its page lies between the
last known page before it and the next known page after it, minus one (9.2). Page
ranges are widened to contain the text, never narrowed to a guess.
"""

from __future__ import annotations

import bisect
import re
from collections.abc import Mapping, Sequence


class Positions:
    """Line numbers count the stored file, frontmatter included; pages are never guessed."""

    def __init__(self, text: str, pages: Sequence[Mapping[str, int | None]] | None) -> None:
        self.length = len(text)
        self.newlines = [m.start() for m in re.finditer("\n", text)]
        entries = pages or []
        self.starts = [int(p["start"] or 0) for p in entries]
        self.pages = [p["page"] for p in entries]
        # the bounds of each entry's page: itself when known, else its known neighbours
        self.low: list[int | None] = []
        self.high: list[int | None] = [None] * len(entries)
        last: int | None = None
        for page in self.pages:
            last = page if page is not None else last
            self.low.append(last)
        nxt: int | None = None
        for i in range(len(entries) - 1, -1, -1):
            page = self.pages[i]
            self.high[i] = page if page is not None else (None if nxt is None else nxt - 1)
            nxt = page if page is not None else nxt

    @property
    def known(self) -> list[int]:
        """The pages the map places, ascending."""
        return [p for p in self.pages if p is not None]

    @property
    def total_lines(self) -> int:
        """Lines of the text; a final newline does not start another line."""
        n = len(self.newlines) + 1
        return n - 1 if self.newlines and self.newlines[-1] == self.length - 1 else n

    def line(self, offset: int) -> int:
        return bisect.bisect_left(self.newlines, offset) + 1

    def line_start(self, line: int) -> int:
        """The offset where a line (from 1) begins."""
        return 0 if line <= 1 else self.newlines[line - 2] + 1

    def line_end(self, line: int) -> int:
        """The offset after a line's newline, or the end of the text."""
        return self.newlines[line - 1] + 1 if line - 1 < len(self.newlines) else self.length

    def _entry(self, offset: int) -> int:
        return bisect.bisect_right(self.starts, offset) - 1

    def page_bounds(self, offset: int) -> tuple[int | None, int | None]:
        """The lowest and highest page a character can be on; None where unbounded."""
        i = self._entry(offset)
        return (self.low[i], self.high[i]) if i >= 0 else (None, None)

    def page_range(self, first: int, last: int) -> tuple[int, int] | None:
        """The offsets of all text that may be on pages `first` to `last`, or None.

        It starts at the first entry that may be on `first` or later and ends before the
        first entry certain to be after `last`, so a boundary in an unknown stretch
        takes in the whole stretch (4.9).
        """
        n = len(self.starts)
        s = next((i for i in range(n) if not _below(self.high[i], first)), None)
        e = next((i for i in range(n) if _above(self.low[i], last)), n)
        if s is None or s >= e:
            return None
        return self.starts[s], self.starts[e] if e < n else self.length

    def span(self, start: int, end: int) -> tuple[int, int, int | None, int | None]:
        last = max(start, end - 1)
        p0, p1 = self.page_bounds(start)[0], self.page_bounds(last)[1]
        if p0 is None or p1 is None:  # unknown pages are never guessed
            p0 = p1 = None
        return self.line(start), self.line(last), p0, p1


def _below(high: int | None, page: int) -> bool:
    """Certainly before `page`: the highest possible page is known and smaller."""
    return high is not None and high < page


def _above(low: int | None, page: int) -> bool:
    """Certainly after `page`: the lowest possible page is known and larger."""
    return low is not None and low > page
