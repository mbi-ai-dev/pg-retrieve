"""The markdown chunker: golden files and the rules of docs/spec.md 12.6.

Golden files fix the output of `length` and `section` on the fixtures of 12.9. When
the chunker's output changes on purpose, bump `markdown.VERSION` and regenerate with
`PGR_UPDATE_GOLDEN=1 pytest tests/test_chunker.py`; a change without a version bump fails.
"""

from __future__ import annotations

import itertools
import json
import os
from pathlib import Path
from typing import Any

import pytest

from pg_retrieve.chunking import ChunkerError, chunker_version, get
from pg_retrieve.chunking.markdown import VERSION
from pg_retrieve.chunking.structure import scan
from pg_retrieve.chunking.types import Chunk, Document
from pg_retrieve.documents.parse import split_frontmatter

GOLDEN = Path(__file__).parent / "golden" / "chunker"
FIXTURES = sorted(p.name for p in GOLDEN.glob("*.md"))
SMALL = {"target_chars": 600, "max_chars": 800, "min_chars": 100, "table_inline_max": 300}
STRATEGIES = ("length", "section")


def document(name: str) -> Document:
    text = (GOLDEN / name).read_text(encoding="utf-8")
    return Document(text, name, split_frontmatter(text).body_start)


def run(doc: Document, strategy: str) -> list[Chunk]:
    return get("markdown").chunk(doc, {**SMALL, "strategy": strategy})


def as_json(chunks: list[Chunk]) -> list[dict[str, Any]]:
    return [
        {
            "seq": c.seq,
            "span": [c.char_start, c.char_end],
            "part": c.part,
            "path": list(c.heading_path),
            "text": c.text,
        }
        for c in chunks
    ]


@pytest.mark.parametrize("name", FIXTURES)
def test_golden(name: str) -> None:
    doc = document(name)
    got = {
        "chunker_version": VERSION,
        **{s: as_json(run(doc, s)) for s in STRATEGIES},
    }
    path = GOLDEN / (name[:-3] + ".json")
    if os.environ.get("PGR_UPDATE_GOLDEN"):
        path.write_text(json.dumps(got, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    expected = json.loads(path.read_text(encoding="utf-8"))
    assert expected["chunker_version"] == VERSION, "regenerate the golden files"
    assert got == expected, "the output changed: bump markdown.VERSION and regenerate"


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("name", FIXTURES)
def test_common_rules(name: str, strategy: str) -> None:
    doc = document(name)
    chunks = run(doc, strategy)
    blocks = scan(doc.text, doc.body_start)
    assert [c.seq for c in chunks] == list(range(len(chunks)))
    for first, second in itertools.pairwise(chunks):
        assert first.char_start < second.char_start, "chunks are in document order"
    for c in chunks:
        assert c.text.strip()
        if c.part == "text":
            assert c.char_end - c.char_start <= SMALL["max_chars"] or _single_block(blocks, c)
        for b in blocks:
            if b.kind in ("code", "math", "heading") and b.end - b.start <= SMALL["max_chars"]:
                assert not (b.start < c.char_start < b.end), f"a chunk starts inside a {b.kind}"
    for b in blocks:  # every block that is not removed is in some chunk (coverage)
        if b.kind in ("image",):
            continue
        covered = any(c.char_start <= b.start < c.char_end for c in chunks) or any(
            c.char_start < b.end and b.start < c.char_end for c in chunks
        )
        assert covered or b.kind == "table", f"{b.kind} at {b.start} is in no chunk"


def _single_block(blocks: Any, c: Chunk) -> bool:
    return any(b.start <= c.char_start and c.char_end <= b.end for b in blocks)


def test_sections_start_without_overlap() -> None:
    chunks = run(document("headings.md"), "length")
    for c in chunks[1:]:
        if c.text.startswith("#"):
            prev = chunks[c.seq - 1]
            assert prev.char_end == c.char_start


def test_heading_path_and_numbers() -> None:
    doc = document("headings.md")
    headings = [b for b in scan(doc.text, doc.body_start) if b.kind == "heading"]
    assert [(h.level, h.number) for h in headings][:3] == [(1, "1"), (2, "1.1"), (3, "A.1")]
    assert ("Setext title", 1) in [(h.title, h.level) for h in headings]
    assert ("Setext section", 2) in [(h.title, h.level) for h in headings]
    assert "# not a heading" not in [h.title for h in headings]
    assert any(h.number == "IV." for h in headings)


def test_tables() -> None:
    chunks = run(document("tables.md"), "length")
    tables = [c for c in chunks if c.part == "table"]
    assert tables, "the large table becomes table chunks"
    for t in tables:
        assert t.text.startswith("Table 1: Cross sections at LEP.\n| Energy | Sigma | Error |")
    text = "".join(c.text for c in chunks if c.part == "text")
    assert "| mass | 91.2 |" in text  # the small table stays inline
    assert "| ~ |" not in text  # the broken table is not indexed


def test_oversized_code_is_split_with_its_fence() -> None:
    chunks = run(document("code_math.md"), "length")
    pieces = [c for c in chunks if "value_" in c.text]
    assert len(pieces) >= 2
    assert all(p.text.startswith("```python\n") for p in pieces)
    assert not any("Intro" in p.text for p in pieces)


def test_images_are_removed() -> None:
    text = "".join(c.text for c in run(document("images.md"), "length"))
    assert "![" not in text
    assert "fig1.png" not in text
    assert "detector layout" in text  # alt text that is not a file name stays
    assert "x.png" not in text


def test_frontmatter_only_gives_nothing() -> None:
    assert run(document("frontmatter_only.md"), "length") == []


def test_version_follows_the_options() -> None:
    assert chunker_version("markdown", {}) == chunker_version(
        "markdown", {"strategy": "length", "target_chars": 3000}
    )
    assert chunker_version("markdown", {}) != chunker_version("markdown", {"overlap": 0.1})
    assert chunker_version("markdown", {}).startswith(f"markdown/{VERSION}/")


@pytest.mark.parametrize(
    "options",
    [
        {"nope": 1},
        {"strategy": "semantic"},
        {"strategy": 5},
        {"min_chars": 5000},
        {"overlap": 0.6},
        {"overlap": "0.1"},
        {"window": 0},
        {"target_chars": True, "min_chars": True, "max_chars": True},
        {"target_chars": 3000.0},
        {"scores": 5},
        {"scores": {"nope": 1}},
        {"scores": {"h1": "high"}},
        {"scores": {"h1": -1}},
        {"decay": None},
        {"decay": 1.5},
        {"pack_level": 0},
        {"pack_level": "2"},
        {"table_inline_max": -1},
        {"table_max_empty": 2},
        {"table_max_garbled": True},
        {"abbreviations": "e.g."},
        {"abbreviations": ["e.g.", ""]},
        {"index_headings": 1},
        {"context_header": "yes"},
    ],
)
def test_bad_options(options: dict[str, Any]) -> None:
    with pytest.raises(ChunkerError):
        chunker_version("markdown", options)


def test_deterministic() -> None:
    doc = document("tables.md")
    assert run(doc, "length") == run(doc, "length")


# regressions -------------------------------------------------------------------------


def inline(text: str, strategy: str = "length") -> list[Chunk]:
    return run(Document(text, "t", 0), strategy)


PARA = "Some words of text here. " * 28 + "\n"  # about 700 characters


def test_fence_in_a_list_item_with_a_blank_line() -> None:
    text = "- item\n  ```python\n  x = 1\n\n  y = 2\n  ```\n\nAfter text.\n\n# Next\n\nMore text.\n"
    blocks = scan(text, 0)
    assert [b.kind for b in blocks] == ["list_item", "code", "paragraph", "heading", "paragraph"]
    code = blocks[1]
    assert text[code.start : code.end] == "  ```python\n  x = 1\n\n  y = 2\n  ```\n"
    assert blocks[3].title == "Next"


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_heading_stays_with_a_large_table(strategy: str) -> None:
    rows = "".join(f"| {i} | value {i}.5 | note {i} |\n" for i in range(40))
    text = f"# A\n\n{PARA}\n## Results\n\n| n | value | note |\n|---|---|---|\n{rows}\n{PARA}"
    chunks = inline(text, strategy)
    for c in chunks:
        assert c.text.strip() != "## Results", "a chunk holds only the heading"
        assert not c.text.rstrip().endswith("## Results"), "a chunk ends with the heading"
    first_table = next(c for c in chunks if c.part == "table")
    assert first_table.text.startswith("## Results\n")
    assert first_table.heading_path == ("A", "Results")
    assert first_table.text.count("| n | value | note |") == 1, "the header appears once"


def test_heading_stays_with_oversized_code() -> None:
    code = "```\n" + "".join(f"line_{i} = {i}\n" for i in range(120)) + "```\n"
    text = f"# A\n\n{PARA}\n## Listing\n\n{code}\n{PARA}"
    chunks = inline(text)
    assert not any(c.text.rstrip().endswith("## Listing") for c in chunks)
    assert any(c.text.startswith("## Listing\n") and "line_0" in c.text for c in chunks)


def test_one_line_html_table_is_split() -> None:
    row = "<tr><td>value 1.2</td><td>x 3.4</td></tr>"
    text = f"{PARA}\n<table>{row * 80}</table>\n\n{PARA}"
    tables = [c for c in inline(text) if c.part == "table"]
    assert len(tables) > 1
    for t in tables:
        assert len(t.text) <= SMALL["max_chars"]
    assert all(t.text.rstrip().endswith(("</tr>", "</table>")) for t in tables)
    assert "".join(text[t.char_start : t.char_end] for t in tables).strip() == (
        f"<table>{row * 80}</table>"
    )


def test_long_line_in_oversized_code_is_split() -> None:
    code = "```\n" + "word " * 400 + "\n```\n"
    pieces = [c for c in inline(f"{PARA}\n{code}\n{PARA}") if "word" in c.text]
    assert len(pieces) > 1
    assert all(len(p.text) <= SMALL["max_chars"] for p in pieces)


def test_table_with_header_only_is_indexed() -> None:
    cols = range(30)
    header = "| " + " | ".join(f"column name {i}" for i in cols) + " |\n"
    delim = "|" + "---|" * len(cols) + "\n"
    text = f"{PARA}\n{header}{delim}\n{PARA}"
    tables = [c for c in inline(text) if c.part == "table"]
    assert len(tables) == 1
    assert "column name 29" in tables[0].text


def test_greek_cells_are_not_garbled() -> None:
    rows = "| μμ | 1.2 |\n| ττ | 2.3 |\n| γγ | 4.4 |\n| ηη | 5.0 |\n| χ² | 3.4 |\n"
    text = f"{PARA}\n| channel | value |\n|---|---|\n{rows}\n{PARA}"
    indexed = "".join(c.text for c in inline(text))
    assert "| μμ | 1.2 |" in indexed


def test_lowercase_words_are_not_captions() -> None:
    from pg_retrieve.chunking.markdown import _CAPTION

    assert _CAPTION.match("Table 1: Cross sections.")
    assert _CAPTION.match("TABLE IV. Results")
    assert not _CAPTION.match("Table values are given in GeV.")
    assert not _CAPTION.match("Tabelle vergleicht die Werte.")


def test_section_never_emits_a_heading_alone() -> None:
    text = "# Title\n\n## Abstract\n\nShort abstract.\n\n## Intro\n\nMore text.\n"
    chunks = inline(text, "section")
    assert all(c.text.strip() not in ("# Title", "## Abstract", "## Intro") for c in chunks)
    assert chunks[0].text.startswith("# Title\n\n## Abstract\n\nShort abstract.")


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_heading_before_a_broken_table_keeps_its_text(strategy: str) -> None:
    text = "# A\n\n## Broken\n\n| ~ | ~ |\n|---|---|\n| ~ | ~ |\n\nText after.\n"
    chunks = inline(text, strategy)
    assert not any(c.text.rstrip().endswith("## Broken") for c in chunks)
    joined = "".join(c.text for c in chunks)
    assert "Text after." in joined
    assert "| ~ |" not in joined


def test_row_cut_with_case_changing_characters() -> None:
    from pg_retrieve.chunking.markdown import _units
    from pg_retrieve.chunking.structure import lines_of

    text = "İİİİİ<td>a</td></tr>" + "b" * 24
    units = _units(text, lines_of(text, 0), 20)
    assert units[0] == (0, 20), "the cut is after </tr>, within the limit"
    assert all(b - a <= 20 for a, b in units)


def test_oversized_code_has_no_fence_only_piece() -> None:
    code = "```\n" + "x = 12345\n" * 119 + "```\n"
    pieces = [c for c in inline(f"{PARA}\n{code}\n{PARA}") if "```" in c.text]
    for p in pieces:
        assert p.text.replace("```", "").strip(), "a piece holds only fences"


def test_short_text_joins_the_block_next_to_it() -> None:
    code = "```\n" + "".join(f"line_{i} = {i}\n" for i in range(120)) + "```\n"
    for text in (f"Intro.\n\n{code}", f"# A\n\n## Listing\n\n{code}\nAfter.\n"):
        for strategy in STRATEGIES:
            chunks = inline(text, strategy)
            assert all(len(c.text) >= 20 for c in chunks), [c.text for c in chunks]
    first = inline(f"Intro.\n\n{code}")[0]
    assert first.text.startswith("Intro.\n\n```\nline_0")
    assert first.char_start == 0


def test_short_text_in_another_section_stays_apart() -> None:
    code = "```\n" + "".join(f"line_{i} = {i}\n" for i in range(120)) + "```\n"
    chunks = inline(f"# A\n\nIntro.\n\n# B\n\n{code}")
    assert chunks[0].text.strip() == "# A\n\nIntro."


def test_heading_path_of_stacked_headings() -> None:
    code = "```\n" + "".join(f"line_{i} = {i}\n" for i in range(120)) + "```\n"
    chunks = inline(f"# A\n\n## Listing\n\n{code}")
    assert {c.heading_path for c in chunks} == {("A", "Listing")}


def test_valid_options_keep_their_version() -> None:
    """A tuple and a list of abbreviations are the same options, with one version."""
    same = {
        "overlap": 0,
        "decay": 1,
        "abbreviations": ("e.g.", "i.e."),
        "scores": {"h1": 99.5},
    }
    as_list = {**same, "abbreviations": ["e.g.", "i.e."]}
    assert chunker_version("markdown", same) == chunker_version("markdown", as_list)


# chunks over max_chars (version 3) ------------------------------------------------------


def _padded(cells: list[str], width: int) -> str:
    return "|" + "|".join(f" {c:<{width}} " for c in cells) + "|\n"


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_table_padding_is_not_indexed(strategy: str) -> None:
    width = 500  # each line alone is longer than max_chars
    rows = "".join(_padded([f"r{i}", f"{i}.5"], width) for i in range(60))
    delim = f"|{'-' * (width + 2)}|{'-' * (width + 2)}|\n"
    text = f"{PARA}\n{_padded(['name', 'value'], width)}{delim}{rows}\n{PARA}"
    tables = [c for c in inline(text, strategy) if c.part == "table"]
    assert 1 < len(tables) < 5
    for t in tables:
        assert len(t.text) <= SMALL["max_chars"]
        assert t.text.startswith("| name | value |\n|---|---|\n| r")
    assert all(any(f"| r{i} | {i}.5 |" in t.text for t in tables) for i in range(60))
    first = tables[0]
    assert text[first.char_start : first.char_end].startswith("| r0 ")  # spans: stored text


def test_a_header_too_wide_to_repeat_is_split() -> None:
    header = "| " + " ".join(f"word{i}" for i in range(300)) + " | b |\n"
    text = f"{PARA}\n{header}|---|---|\n| last | 1.5 |\n\n{PARA}"
    tables = [c for c in inline(text) if c.part == "table"]
    assert len(tables) > 1
    assert all(len(t.text) <= SMALL["max_chars"] for t in tables)
    joined = " ".join(t.text for t in tables).split()
    assert [w for w in joined if w.startswith("word")] == [f"word{i}" for i in range(300)]
    assert "| last | 1.5 |" in tables[-1].text


def test_a_long_opening_line_is_not_repeated() -> None:
    text = f"{PARA}\n$$ {'a + ' * 100}\n" + "b + c\n" * 300 + f"$$\n\n{PARA}"
    chunks = inline(text)
    assert all(len(c.text) <= SMALL["max_chars"] for c in chunks)
    assert sum("a + a" in c.text for c in chunks) == 1
    assert sum(c.text.startswith("$$\nb + c") for c in chunks) >= 2


@pytest.mark.parametrize("before", ["## A heading that takes some room here", "Short text."])
def test_text_before_a_nearly_full_block(before: str) -> None:
    code = "```\n" + "x = 1\n" * 131 + "```\n"  # fits max_chars alone, not with the text
    assert len(code) < SMALL["max_chars"] < len(code) + len(before)
    for strategy in STRATEGIES:
        chunks = inline(f"# T\n\n{PARA}\n{before}\n\n{code}\n{PARA}", strategy)
        assert all(len(c.text) <= SMALL["max_chars"] for c in chunks)
        assert not any(c.text.strip() == before and before[0] == "#" for c in chunks)
        assert sum(c.text.count("x = 1") for c in chunks) == 131


def test_long_text_over_an_underline_is_no_heading() -> None:
    text = f"{'garbled scan ' * 100}\n==\n\nAfter.\n"
    assert [b.kind for b in scan(text, 0)] == ["paragraph", "paragraph"]
    assert scan("Title\n===\nText.\n", 0)[0].title == "Title"
