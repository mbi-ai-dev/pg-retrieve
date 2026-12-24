"""The built-in `markdown` chunker: `length` and `section` strategies (docs/spec.md 12).

Pure functions of the text, the title and the options (12.9). Any change of output for
the same input must bump VERSION; the golden tests enforce it.
"""

from __future__ import annotations

import bisect
import itertools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pg_retrieve.chunking.structure import (
    ATOMIC,
    DEFAULT_ABBREVIATIONS,
    Block,
    lines_of,
    scan,
    sentence_starts,
)
from pg_retrieve.chunking.types import Chunk, ChunkerError, Document

NAME = "markdown"
VERSION = "3"

DEFAULTS: dict[str, Any] = {
    "strategy": "length",
    "target_chars": 3000,
    "max_chars": 3600,
    "min_chars": 500,
    "overlap": 0.15,
    "window": 0.3,
    "scores": {
        "h1": 100,
        "h2": 90,
        "h3": 80,
        "h4": 70,
        "block": 60,
        "paragraph": 20,
        "list_item": 10,
        "sentence": 5,
        "line": 2,
        "space": 1,
    },
    "decay": 0.7,
    "pack_level": 2,
    "table_inline_max": 1200,
    "table_max_empty": 0.5,
    "table_max_garbled": 0.3,
    "abbreviations": list(DEFAULT_ABBREVIATIONS),
    "index_headings": True,
    "context_header": True,
}
STRATEGIES = ("length", "section")  # `semantic` is specified but not built (12.9)


def effective_options(options: Mapping[str, Any]) -> dict[str, Any]:
    """The options with defaults filled in, checked; these define the chunker version."""
    unknown = sorted(set(options) - set(DEFAULTS))
    if unknown:
        raise ChunkerError(f"unknown chunker options: {', '.join(unknown)}")
    out = {**DEFAULTS, **options}
    scores = options.get("scores", {})
    if not isinstance(scores, Mapping):
        raise ChunkerError("scores must be a mapping of break kinds to numbers")
    out["scores"] = {**DEFAULTS["scores"], **scores}
    if set(out["scores"]) != set(DEFAULTS["scores"]):
        raise ChunkerError("scores: unknown break kinds")
    for kind, value in out["scores"].items():
        if not _number(value) or value < 0:
            raise ChunkerError(f"scores.{kind} must be a number >= 0")
    if not isinstance(out["strategy"], str) or out["strategy"] not in STRATEGIES:
        raise ChunkerError(
            f"strategy {out['strategy']!r} is not available (built: length, section)"
        )
    t, mx, mn = out["target_chars"], out["max_chars"], out["min_chars"]
    if not (_integer(t) and _integer(mx) and _integer(mn) and 0 < mn <= t <= mx):
        raise ChunkerError("sizes must be integers with 0 < min_chars <= target_chars <= max_chars")
    _in_range(out, "overlap", 0, 0.5, upper_open=True)
    _in_range(out, "window", 0, 1, lower_open=True)
    _in_range(out, "decay", 0, 1)
    _in_range(out, "table_max_empty", 0, 1)
    _in_range(out, "table_max_garbled", 0, 1)
    if not (_integer(out["pack_level"]) and 1 <= out["pack_level"] <= 6):
        raise ChunkerError("pack_level must be an integer from 1 to 6")
    if not (_integer(out["table_inline_max"]) and out["table_inline_max"] >= 0):
        raise ChunkerError("table_inline_max must be an integer >= 0")
    abbreviations = out["abbreviations"]
    if not isinstance(abbreviations, list | tuple) or not all(
        isinstance(a, str) and a for a in abbreviations
    ):
        raise ChunkerError("abbreviations must be a list of non-empty strings")
    out["abbreviations"] = list(abbreviations)
    for flag in ("index_headings", "context_header"):
        if not isinstance(out[flag], bool):
            raise ChunkerError(f"{flag} must be true or false")
    return out


def _integer(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _in_range(
    opts: dict[str, Any],
    name: str,
    lo: float,
    hi: float,
    *,
    lower_open: bool = False,
    upper_open: bool = False,
) -> None:
    v = opts[name]
    ok = _number(v) and (v > lo if lower_open else v >= lo) and (v < hi if upper_open else v <= hi)
    if not ok:
        left, right = "(" if lower_open else "[", ")" if upper_open else "]"
        raise ChunkerError(f"{name} must be a number in {left}{lo}, {hi}{right}")


@dataclass(frozen=True)
class Point:
    pos: int
    base: float
    heading: bool  # a cut here starts a new section: no overlap across it


class MarkdownChunker:
    name = NAME
    version = VERSION

    def chunk(self, doc: Document, options: Mapping[str, Any], embed: Any = None) -> list[Chunk]:
        return chunk(doc, options)


def chunk(doc: Document, options: Mapping[str, Any]) -> list[Chunk]:
    opts = effective_options(options)
    text = doc.text
    blocks = scan(text, doc.body_start)
    if not blocks:
        return []
    headings = [b for b in blocks if b.kind == "heading"]
    regions = _regions(text, blocks, opts)

    index = {b.start: k for k, b in enumerate(blocks)}
    # alternating flows and blocks that left the flow: flow, block, flow, ..., flow
    groups: list[tuple[Block | None, list[Span]]] = []
    seg_start = blocks[0].start
    for block, pieces in regions:
        lead = _leading_headings(blocks, index[block.start], seg_start)
        if lead is not None and pieces:  # a heading belongs to the block below it (12.3)
            groups.append((None, _flow(text, blocks, seg_start, lead, opts)))
            _, e, part, body = pieces[0]
            pieces = [(lead, e, part, text[lead : block.start] + body), *pieces[1:]]
        else:
            groups.append((None, _flow(text, blocks, seg_start, block.start, opts)))
        groups.append((block, pieces))
        seg_start = block.end
    groups.append((None, _flow(text, blocks, seg_start, len(text), opts)))
    _join_small_neighbours(text, groups, headings, opts)

    spans = sorted((s for _, group in groups for s in group), key=lambda s: (s[0], s[1]))
    out: list[Chunk] = []
    for start, end, part, body in spans:
        if not body.strip():
            continue
        path = _heading_path(headings, _path_position(blocks, index, start))
        out.append(Chunk(len(out), start, end, part, path, body))  # type: ignore[arg-type]
    return out


Span = tuple[int, int, str, str]  # start, end, part, text


def _join_small_neighbours(
    text: str,
    groups: list[tuple[Block | None, list[Span]]],
    headings: list[Block],
    opts: dict[str, Any],
) -> None:
    """Text shorter than min_chars next to a block piece joins it, in the same section (12.6)."""
    mn, mx = opts["min_chars"], opts["max_chars"]
    for k, (block, pieces) in enumerate(groups):
        if block is None or not pieces:
            continue
        path = _heading_path(headings, block.start)
        before, after = groups[k - 1][1], groups[k + 1][1]
        if before:
            fs, fe, _, fb = before[-1]
            s, e, part, body = pieces[0]
            joined = fb + text[fe:s] + body
            if fe - fs < mn and len(joined) <= mx and _heading_path(headings, fs) == path:
                before.pop()
                pieces[0] = (fs, e, part, joined)
        if after:
            fs, fe, _, fb = after[0]
            s, e, part, body = pieces[-1]
            joined = body + text[e:fs] + fb
            if fe - fs < mn and len(joined) <= mx and _heading_path(headings, fs) == path:
                after.pop(0)
                pieces[-1] = (s, fe, part, joined)


def _path_position(blocks: list[Block], index: dict[int, int], start: int) -> int:
    """Where a chunk's heading path is taken: its start, or the last of the headings it
    starts with, so a chunk beginning with "## 4" and "### 4.1" is in 4.1 (12.6)."""
    k = index.get(start)
    if k is None or blocks[k].kind != "heading":
        return start
    while k + 1 < len(blocks) and blocks[k + 1].kind == "heading":
        k += 1
    return blocks[k].start


def _leading_headings(blocks: list[Block], k: int, seg_start: int) -> int | None:
    """Where the run of headings directly before block k starts, if there is one."""
    lead = None
    while k > 0 and blocks[k - 1].kind == "heading" and blocks[k - 1].start >= seg_start:
        k -= 1
        lead = blocks[k].start
    return lead


# tables (12.7) ------------------------------------------------------------------------

_CAPTION = re.compile(r"^[ \t]*(?:\*\*|_)?(?i:table|tab\.|tabelle)[ \t]*[0-9IVX]")


def _cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_delim(line: str) -> bool:
    return bool(re.match(r"^[ \t]*\|?[ \t]*:?-+:?[ \t]*(\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$", line))


def _broken(text: str, table: Block, opts: dict[str, Any]) -> bool:
    """Too many empty or garbled cells (12.7); pipe tables only."""
    if text[table.start : table.start + 20].lstrip().lower().startswith("<table"):
        return False
    cells = [
        c
        for ln in lines_of(text[: table.end], table.start)
        if not _is_delim(ln.text)
        for c in _cells(ln.text)
    ]
    if not cells:
        return True
    filled = [c for c in cells if c]
    empty = 1 - len(filled) / len(cells)
    garbled = sum(1 for c in filled if _garbled(c)) / len(filled) if filled else 1.0
    return bool(empty > opts["table_max_empty"] or garbled > opts["table_max_garbled"])


# Letters and digits as explicit ranges, so physics notation (Greek letters, superscript
# digits) and accented text count as content: ASCII, Latin-1 and Latin Extended letters
# without the multiplication and division signs, Greek, Cyrillic, superscript and
# subscript digits and letters, and the micro sign.
_ALNUM = re.compile(
    "[A-Za-z0-9\u00b2\u00b3\u00b5\u00b9\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f"
    "\u0370-\u03ff\u0400-\u04ff\u2070-\u209f]"
)


def _garbled(cell: str) -> bool:
    """A single letter or symbol, or no letter or digit at all; single digits are data."""
    if len(cell) == 1:
        return not cell.isdigit()
    return not _ALNUM.search(cell)


def _caption(text: str, blocks: list[Block], index: int) -> str:
    for j in (index - 1, index + 1, index - 2, index + 2):
        if 0 <= j < len(blocks) and blocks[j].kind == "paragraph":
            para = text[blocks[j].start : blocks[j].end].strip()
            if _CAPTION.match(para):
                return para
    return ""


def _regions(
    text: str, blocks: list[Block], opts: dict[str, Any]
) -> list[tuple[Block, list[tuple[int, int, str, str]]]]:
    """Blocks that leave the text flow, with the chunks they become (12.6, 12.7).

    Large tables become table chunks, and code or math longer than max_chars pieces of
    their own, split at line ends. Broken tables stay in the flow, which drops them
    from the index text, so headings before them keep their text.
    """
    out = []
    for i, b in enumerate(blocks):
        size = b.end - b.start
        if b.kind == "table":
            if size <= opts["table_inline_max"] or _broken(text, b, opts):
                continue  # stays in the flow as an atomic block; a broken one is dropped there
            out.append((b, _table_chunks(text, b, _caption(text, blocks, i), opts)))
        elif b.kind in ("code", "math"):
            lead = _leading_headings(blocks, i, 0)  # headings stay with the block (12.3)
            if b.end - (b.start if lead is None else lead) <= opts["max_chars"]:
                continue
            out.append((b, _block_pieces(text, b, opts)))
    return out


_PADDING = re.compile(r"[ \t]{2,}")
_DASHES = re.compile(r"(?<![^|: \t\n])-{4,}(?![^|: \t\n])")


def _squeeze(table: str) -> str:
    """Table text without column padding: runs of spaces and of delimiter dashes (12.7)."""
    return _DASHES.sub("---", _PADDING.sub(" ", table))


_ROW_END = re.compile(r"</tr>", re.IGNORECASE)


def _units(text: str, lines: list[Any], limit: int) -> list[tuple[int, int]]:
    """Line spans, with any line longer than `limit` cut further (12.6 "Long sentences").

    A cut goes after the last `</tr>` (one-line HTML tables), else after the last space
    or tab, else at the limit.
    """
    out: list[tuple[int, int]] = []
    for ln in lines:
        a, b = ln.start, ln.stop
        while b - a > limit:
            seg = text[a : a + limit]
            rows = [m.end() for m in _ROW_END.finditer(seg)]
            if rows and rows[-1] < limit:
                cut = a + rows[-1]
            else:
                k = max(seg.rfind(" "), seg.rfind("\t"))
                cut = a + k + 1 if k > 0 else a + limit
            out.append((a, cut))
            a = cut
        out.append((a, b))
    return out


_OPENER = re.compile(r"[ \t]*(?:`{3,}|~{3,}|\$\$|\\\[)")
_OPENING_MAX = 80  # a longer opening line holds content and is not repeated


def _block_pieces(text: str, block: Block, opts: dict[str, Any]) -> list[tuple[int, int, str, str]]:
    """An oversized code or math block at line ends; the opening line starts every piece,
    or only its fence or math marker when the line is long."""
    lines = lines_of(text[: block.end], block.start)
    opening = lines[0].text
    if len(opening) > _OPENING_MAX:
        m = _OPENER.match(opening)
        opening = m.group(0) if m else ""
    opening += "\n"
    limit = max(opts["target_chars"] - len(opening), opts["min_chars"])
    batch: list[tuple[int, int]] = []
    size = 0
    batches: list[list[tuple[int, int]]] = []
    for a, b in _units(text, lines, limit):
        if batch and size + (b - a) > limit:
            batches.append(batch)
            batch, size = [], 0
        batch.append((a, b))
        size += b - a
    if batches and size < opts["min_chars"]:  # never a piece that is only the closing fence
        last = batches[-1]
        if len(opening) + last[-1][1] - last[0][0] + size <= opts["max_chars"]:
            batches[-1] = last + batch
            batch = []
    if batch:
        batches.append(batch)
    return [_block_piece(text, units, block.start, opening) for units in batches]


def _block_piece(
    text: str, units: list[tuple[int, int]], block_start: int, opening: str
) -> tuple[int, int, str, str]:
    start, end = units[0][0], units[-1][1]
    body = text[start:end]
    return (start, end, "text", body if start == block_start else opening + body)


def _table_chunks(
    text: str, table: Block, caption: str, opts: dict[str, Any]
) -> list[tuple[int, int, str, str]]:
    lines = lines_of(text[: table.end], table.start)
    header: list[str] = []
    rows = lines
    for k, ln in enumerate(lines):
        if _is_delim(ln.text):
            header = [x.text for x in lines[: k + 1]]
            rows = lines[k + 1 :]
            break
    room = opts["target_chars"] - opts["min_chars"]  # what a piece can spend on its head
    if len(caption) > room:
        caption = ""  # it is in the text around the table
    head = "\n".join(([caption] if caption else []) + [_squeeze(x) for x in header])
    most = room if rows else opts["max_chars"] - 1
    if len(head) > most:  # too wide to repeat: the header is split like the rows
        head, rows = caption, lines
    if not rows:  # a header without data rows is still text to index
        return [(lines[0].start, lines[-1].stop, "table", f"{head}\n")]
    limit = max(opts["target_chars"] - len(head) - 1, opts["min_chars"])
    pieces: list[tuple[int, int, str, str]] = []
    batch: list[tuple[int, int]] = []
    size = len(head)
    units: list[tuple[int, int]] = []
    for row in rows:  # sizes are those of the index text, without padding
        fits = len(_squeeze(text[row.start : row.stop])) <= limit
        units += [(row.start, row.stop)] if fits else _units(text, [row], limit)
    for a, b in units:
        length = len(_squeeze(text[a:b]))
        if batch and size + length > opts["target_chars"]:
            pieces.append(_table_piece(text, batch, head))
            batch, size = [], len(head)
        batch.append((a, b))
        size += length
    if batch:
        pieces.append(_table_piece(text, batch, head))
    return pieces


def _table_piece(text: str, units: list[tuple[int, int]], head: str) -> tuple[int, int, str, str]:
    start, end = units[0][0], units[-1][1]
    body = _squeeze(text[start:end]).rstrip("\n")
    return (start, end, "table", f"{head}\n{body}\n" if head else f"{body}\n")


# the text flow -------------------------------------------------------------------------


def _flow(
    text: str, blocks: list[Block], start: int, end: int, opts: dict[str, Any]
) -> list[tuple[int, int, str, str]]:
    inside = [b for b in blocks if b.start >= start and b.end <= end]
    if not inside:
        return []
    start = inside[0].start
    end = inside[-1].end
    points = _points(text, inside, opts)
    atomic = [(b.start, b.end) for b in inside if b.kind in ATOMIC]
    if opts["strategy"] == "section":
        cuts = _section(inside, points, start, end, opts, atomic)
    else:
        cuts = _length(points, start, end, opts, atomic)
    return [(s, e, "text", _index_text(text, inside, s, e, opts)) for s, e in cuts]


def _points(text: str, blocks: list[Block], opts: dict[str, Any]) -> list[Point]:
    """Break points with their base scores (12.3, 12.5.1)."""
    sc = opts["scores"]
    pts: list[Point] = []
    for prev, cur in itertools.pairwise(blocks):
        if prev.kind == "heading":
            continue  # a heading belongs to the text below it
        if cur.kind == "heading":
            pts.append(Point(cur.start, sc[f"h{min(cur.level, 4)}"], True))
        elif prev.kind in ("code", "math", "table", "rule"):
            pts.append(Point(cur.start, sc["block"], False))
        elif prev.kind == "list_item" and cur.kind == "list_item":
            pts.append(Point(cur.start, sc["list_item"], False))
        else:
            pts.append(Point(cur.start, sc["paragraph"], False))
    for b in blocks:
        if b.kind in ("paragraph", "list_item"):
            for pos in sentence_starts(text, b.start, b.end, tuple(opts["abbreviations"])):
                if b.start < pos < b.end:
                    pts.append(Point(pos, sc["sentence"], False))
            for ln in lines_of(text[: b.end], b.start)[1:]:
                pts.append(Point(ln.start, sc["line"], False))
            for m in re.finditer(r"[ \t]+", text[b.start : b.end]):
                pos = b.start + m.end()
                if b.start < pos < b.end and text[pos - 1] != "\n" and text[pos : pos + 1] != "\n":
                    pts.append(Point(pos, sc["space"], False))
    best: dict[int, Point] = {}
    for p in pts:  # one point per position, the highest score
        if p.pos not in best or p.base > best[p.pos].base:
            best[p.pos] = p
    return [best[k] for k in sorted(best)]


def _length(
    points: list[Point],
    start: int,
    end: int,
    opts: dict[str, Any],
    atomic: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    target, mx, mn = opts["target_chars"], opts["max_chars"], opts["min_chars"]
    window = target * opts["window"]
    positions = [p.pos for p in points]
    cuts: list[tuple[int, int]] = []
    heading_cut: list[bool] = []
    s = start
    while True:
        if end - s <= mx:
            cuts.append((s, end))
            heading_cut.append(False)
            break
        lo, hi, t_end = s + target - window, s + mx, s + target
        cands = _between(points, positions, max(lo, s + 1), hi)
        if not cands:
            cands = _between(points, positions, s + mn, hi)
        if cands:
            decay = float(opts["decay"])
            cut = max(cands, key=lambda p: (_score(p, t_end, window, decay), -p.pos))
        else:  # no break point at all: a hard cut, but never inside an atomic block
            hard = hi
            for a, b in atomic:
                if a < hard < b:
                    early = _between(points, positions, s + 1, a)
                    if early:  # a short chunk before the block, not one over the limit
                        cuts.append((s, early[-1].pos))
                        heading_cut.append(early[-1].heading)
                        s = early[-1].pos
                    hard = b
                    break
            if hard > hi and s + mx > hi:  # moved past the short chunk: start again there
                continue
            cut = Point(min(hard, end), 0, False)
            if cut.pos >= end:
                cuts.append((s, end))
                heading_cut.append(False)
                break
        cuts.append((s, cut.pos))
        heading_cut.append(cut.heading)
        s = _overlap_start(points, positions, s, cut, opts)
    return _merge_small_last(cuts, heading_cut, mn, mx)


def _score(p: Point, t_end: int, window: float, decay: float) -> float:
    """base x (1 - decay x (d / W)^2); past the target the distance counts double."""
    d = (t_end - p.pos) if p.pos <= t_end else 2 * (p.pos - t_end)
    return p.base * (1 - decay * (d / window) ** 2)


def _between(points: list[Point], positions: list[int], lo: float, hi: float) -> list[Point]:
    i = bisect.bisect_left(positions, lo)
    j = bisect.bisect_right(positions, hi)
    return points[i:j]


def _overlap_start(
    points: list[Point], positions: list[int], s: int, cut: Point, opts: dict[str, Any]
) -> int:
    """Where the next chunk starts: before the cut by the overlap, never across a heading."""
    if cut.heading or opts["overlap"] == 0:
        return cut.pos
    want = cut.pos - opts["overlap"] * opts["target_chars"]
    region = _between(points, positions, max(want, s + 1), cut.pos - 1)
    headings = [p for p in region if p.heading]
    if headings:
        return headings[-1].pos  # stay within the section
    for p in region:  # the first sentence or line start, never inside a block
        if p.base >= opts["scores"]["line"]:
            return p.pos
    return cut.pos


def _merge_small_last(
    cuts: list[tuple[int, int]], heading_cut: list[bool], mn: int, mx: int
) -> list[tuple[int, int]]:
    if len(cuts) >= 2:
        (ps, pe), (_, le) = cuts[-2], cuts[-1]
        if le - pe < mn and not heading_cut[-2] and le - ps <= mx:
            return [*cuts[:-2], (ps, le)]
    return cuts


def _section(
    blocks: list[Block],
    points: list[Point],
    start: int,
    end: int,
    opts: dict[str, Any],
    atomic: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Whole sections, packed up to the target, long ones cut with `length` (12.5.2)."""
    bounds = [b for b in blocks if b.kind == "heading" and b.start > start]
    sections: list[tuple[int, int, int]] = []  # start, end, level of its heading
    first = blocks[0]
    level = first.level if first.kind == "heading" else 99
    s = start
    for h in bounds:
        sections.append((s, h.start, level))
        s, level = h.start, h.level
    sections.append((s, end, level))
    body = [b.start for b in blocks if b.kind != "heading"]

    def only_heading(sec: tuple[int, int, int]) -> bool:
        i = bisect.bisect_left(body, sec[0])
        return not (i < len(body) and body[i] < sec[1])

    merged: list[tuple[int, int, int]] = []
    for sec in sections:  # a section that is only its heading joins the next one (12.3)
        if merged and only_heading(merged[-1]):
            prev = merged.pop()
            sec = (prev[0], sec[1], prev[2])
        merged.append(sec)
    sections = merged

    out: list[tuple[int, int]] = []
    pack: tuple[int, int] | None = None
    for s, e, lvl in sections:
        if e - s > opts["max_chars"]:
            if pack:
                out.append(pack)
                pack = None
            inner = [p for p in points if s < p.pos < e]
            out += _length(inner, s, e, opts, atomic)
            continue
        if pack and lvl > opts["pack_level"] and e - pack[0] <= opts["target_chars"]:
            pack = (pack[0], e)
            continue
        if pack:
            out.append(pack)
        pack = (s, e)
    if pack:
        out.append(pack)
    return out


# index text (12.7) ---------------------------------------------------------------------

_INLINE_IMAGE = re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)")
_FILE_NAME = re.compile(r"^[^ ]*\.(?:png|jpe?g|gif|svg|tiff?|bmp|eps|pdf|webp)$", re.IGNORECASE)


def _alt(m: re.Match[str]) -> str:
    alt = m.group(1).strip()
    return "" if not alt or _FILE_NAME.match(alt) else alt


def _index_text(text: str, blocks: list[Block], s: int, e: int, opts: dict[str, Any]) -> str:
    """The span without images and broken inline tables."""
    parts: list[str] = []
    pos = s
    for b in blocks:
        if b.end <= s or b.start >= e:
            continue
        drop = b.kind == "image" or (b.kind == "table" and _broken(text, b, opts))
        if drop:
            parts.append(text[pos : max(pos, b.start)])
            pos = max(pos, b.end)
    parts.append(text[pos:e])
    return _INLINE_IMAGE.sub(_alt, "".join(parts))


def _heading_path(headings: list[Block], pos: int) -> tuple[str, ...]:
    stack: list[Block] = []
    for h in headings:
        if h.start > pos:
            break
        while stack and stack[-1].level >= h.level:
            stack.pop()
        stack.append(h)
    return tuple(h.title for h in stack)
