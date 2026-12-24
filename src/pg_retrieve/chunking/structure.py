"""The structure pass of the markdown chunker (docs/spec.md 12.3).

A line scanner, not a CommonMark parser: it recognises what Docling and hand-written
Markdown produce and treats everything else as paragraph text. Pure and deterministic:
explicit character classes, no locale.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_ATX = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
_ATX_EMPTY = re.compile(r"^ {0,3}(#{1,6})[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_INDENTED_FENCE = re.compile(r"^[ \t]+(`{3,}|~{3,})")  # a fence in a list item's continuation
_SETEXT_1 = re.compile(r"^ {0,3}=+[ \t]*$")
_SETEXT_2 = re.compile(r"^ {0,3}-+[ \t]*$")
_TITLE_MAX = 300  # more text above an underline is a garbled scan, not a heading
_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_IMAGE = re.compile(r"^[ \t]*!\[[^\]\n]*\]\([^)\n]*\)[ \t]*$")
_LIST = re.compile(r"^[ \t]*(?:[-*+]|[0-9]{1,9}[.)])[ \t]+")
_TABLE_LINE = re.compile(r"^[ \t]*\|")
_TABLE_DELIM = re.compile(r"^[ \t]*\|?[ \t]*:?-{1,}:?[ \t]*(?:\|[ \t]*:?-{1,}:?[ \t]*)*\|?[ \t]*$")
_HTML_TABLE_OPEN = re.compile(r"^[ \t]*<table\b", re.IGNORECASE)
_HTML_TABLE_CLOSE = re.compile(r"</table>", re.IGNORECASE)
_MATH_OPEN = re.compile(r"^[ \t]*(\$\$|\\\[)")
_NUMBER = re.compile(
    r"^((?:[0-9]+(?:\.[0-9]+)*\.?)|(?:[A-Z](?:\.[0-9]+)+\.?)|(?:[IVXLC]+\.))[ \t]+"
)

ATOMIC = frozenset({"heading", "code", "math", "table", "image", "rule"})
"""Kinds a chunk boundary never falls inside (tables are split by rows, 12.7)."""


@dataclass(frozen=True)
class Block:
    kind: str  # heading, code, math, table, image, rule, list_item, paragraph
    start: int  # offsets into the stored text, end exclusive (includes the final newline)
    end: int
    level: int = 0  # headings
    title: str = ""  # headings
    number: str | None = None  # headings: "4.2", "A.1", "IV."


@dataclass(frozen=True)
class Line:
    start: int
    end: int  # without the newline
    stop: int  # after the newline
    text: str


def lines_of(text: str, start: int) -> list[Line]:
    out: list[Line] = []
    pos = start
    n = len(text)
    while pos < n:
        nl = text.find("\n", pos)
        end = n if nl < 0 else nl
        stop = n if nl < 0 else nl + 1
        out.append(Line(pos, end, stop, text[pos:end]))
        pos = stop
    return out


def _blank(line: Line) -> bool:
    return not line.text.strip()


def _heading(kind_level: int, title: str, start: int, end: int) -> Block:
    title = title.strip()
    m = _NUMBER.match(title)
    return Block("heading", start, end, kind_level, title, m.group(1) if m else None)


def _starts_block(lines: list[Line], i: int) -> bool:
    """Whether line i starts a block that interrupts a paragraph."""
    t = lines[i].text
    return bool(
        _ATX.match(t)
        or _ATX_EMPTY.match(t)
        or _FENCE.match(t)
        or _MATH_OPEN.match(t)
        or _IMAGE.match(t)
        or _HTML_TABLE_OPEN.match(t)
        or (_LIST.match(t) and not t.startswith(("    ", "\t")))
        or (_TABLE_LINE.match(t) and _table_run_has_delimiter(lines, i))
    )


def _fence_end(lines: list[Line], i: int, fence: str) -> int:
    """The index of the line closing the fence opened at line i, or the last line."""
    for j in range(i + 1, len(lines)):
        stripped = lines[j].text.strip()
        if stripped.startswith(fence[0] * len(fence)) and set(stripped) == {fence[0]}:
            return j
    return len(lines) - 1


def _table_run_has_delimiter(lines: list[Line], i: int) -> bool:
    j = i
    while j < len(lines) and _TABLE_LINE.match(lines[j].text):
        if _TABLE_DELIM.match(lines[j].text) and "-" in lines[j].text:
            return True
        j += 1
    return False


def scan(text: str, body_start: int) -> list[Block]:
    """The blocks of the text after the frontmatter, in order, without blank lines."""
    lines = lines_of(text, body_start)
    blocks: list[Block] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        t = line.text
        if _blank(line):
            i += 1
            continue
        if m := _FENCE.match(t):
            last = _fence_end(lines, i, m.group(1))
            blocks.append(Block("code", line.start, lines[last].stop))
            i = last + 1
            continue
        if m := _MATH_OPEN.match(t):
            opener = m.group(1)
            closer = "$$" if opener == "$$" else "\\]"
            rest = t[m.end() :]
            j = i
            if closer not in rest:
                j = i + 1
                while j < n and not lines[j].text.rstrip().endswith(closer):
                    j += 1
                j = min(j, n - 1)
            blocks.append(Block("math", line.start, lines[j].stop))
            i = j + 1
            continue
        if m := _ATX.match(t):
            blocks.append(_heading(len(m.group(1)), m.group(2), line.start, line.stop))
            i += 1
            continue
        if m := _ATX_EMPTY.match(t):
            blocks.append(_heading(len(m.group(1)), "", line.start, line.stop))
            i += 1
            continue
        if _HTML_TABLE_OPEN.match(t):
            j = i
            while j < n and not _HTML_TABLE_CLOSE.search(lines[j].text):
                j += 1
            j = min(j, n - 1)
            blocks.append(Block("table", line.start, lines[j].stop))
            i = j + 1
            continue
        if _TABLE_LINE.match(t) and _table_run_has_delimiter(lines, i):
            j = i
            while j < n and _TABLE_LINE.match(lines[j].text):
                j += 1
            blocks.append(Block("table", line.start, lines[j - 1].stop))
            i = j
            continue
        if _IMAGE.match(t):
            blocks.append(Block("image", line.start, line.stop))
            i += 1
            continue
        if _RULE.match(t):
            blocks.append(Block("rule", line.start, line.stop))
            i += 1
            continue
        if _LIST.match(t):
            j = i + 1
            while j < n and not _blank(lines[j]) and lines[j].text.startswith((" ", "\t")):
                if _LIST.match(lines[j].text) and len(lines[j].text) - len(
                    lines[j].text.lstrip()
                ) <= len(t) - len(t.lstrip()):
                    break
                if _INDENTED_FENCE.match(lines[j].text):
                    break  # a fenced block in the item is scanned as code, blank lines and all
                j += 1
            blocks.append(Block("list_item", line.start, lines[j - 1].stop))
            if j < n and (m := _INDENTED_FENCE.match(lines[j].text)):
                last = _fence_end(lines, j, m.group(1))
                blocks.append(Block("code", lines[j].start, lines[last].stop))
                j = last + 1
            i = j
            continue
        # paragraph, possibly a setext heading
        j = i + 1
        while j < n and not _blank(lines[j]):
            nxt = lines[j].text
            if _SETEXT_1.match(nxt) or (_SETEXT_2.match(nxt) and not _LIST.match(nxt)):
                level = 1 if _SETEXT_1.match(nxt) else 2
                title = " ".join(x.text.strip() for x in lines[i:j])
                if len(title) > _TITLE_MAX:
                    blocks.append(Block("paragraph", line.start, lines[j].stop))
                    break
                blocks.append(_heading(level, title, line.start, lines[j].stop))
                break
            if _starts_block(lines, j) or _RULE.match(nxt):
                blocks.append(Block("paragraph", line.start, lines[j - 1].stop))
                break
            j += 1
        else:
            blocks.append(Block("paragraph", line.start, lines[j - 1].stop))
            i = j
            continue
        i = j + 1 if blocks[-1].end == lines[j].stop else j  # past an underline
    return blocks


# sentences (12.3) ----------------------------------------------------------------------

DEFAULT_ABBREVIATIONS = (
    "e.g.",
    "i.e.",
    "Fig.",
    "Figs.",
    "Eq.",
    "Eqs.",
    "Ref.",
    "Refs.",
    "et al.",
    "cf.",
    "vs.",
    "Sec.",
    "No.",
    "approx.",
    "resp.",
)
_BOUNDARY = re.compile(r"[.?!:][\"')\]]*[ \t\n]+(?=[A-Z0-9(\[])")
_INITIAL = re.compile(r"(?:^|[ \t\n(])[A-Z]\.$")


def sentence_starts(text: str, start: int, end: int, abbreviations: tuple[str, ...]) -> list[int]:
    """Offsets inside [start, end) where a new sentence begins."""
    out: list[int] = []
    segment = text[start:end]
    math = _math_spans(segment)
    for m in _BOUNDARY.finditer(segment):
        dot = m.start()
        if any(a <= dot < b for a, b in math):
            continue
        before = segment[max(0, dot - 12) : dot + 1]
        if segment[dot] == "." and (
            any(before.endswith(a) for a in abbreviations) or _INITIAL.search(before)
        ):
            continue
        out.append(start + m.end())
    return out


def _math_spans(segment: str) -> list[tuple[int, int]]:
    spans = []
    for m in re.finditer(r"\$[^$\n]+\$", segment):
        spans.append((m.start(), m.end()))
    return spans
