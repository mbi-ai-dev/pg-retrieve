from __future__ import annotations

import hashlib

import pytest

from pg_retrieve.client import content_hash, normalise_text, payload_hash
from pg_retrieve.documents.parse import count_lines, split_frontmatter, title_of
from pg_retrieve.profiles import BUILTIN, derive, normalise, payload_aliases

DOC = "---\ntitle: Measurement of R_b\nyear: 1996\ndate: 1996-07-01\n---\n# Heading\n\nText.\n"


def test_frontmatter_and_body() -> None:
    parsed = split_frontmatter(DOC)
    assert parsed.frontmatter == {"title": "Measurement of R_b", "year": 1996, "date": "1996-07-01"}
    assert DOC[parsed.body_start :].startswith("# Heading")
    assert parsed.warnings == []


@pytest.mark.parametrize(
    ("text", "warning"),
    [
        ("---\ntitle: [unclosed\n---\nbody\n", "does not parse"),
        ("---\n- a\n- b\n---\nbody\n", "not a mapping"),
        ("---\ntitle: x\nno end\n", "not closed"),
    ],
)
def test_bad_frontmatter_is_a_warning(text: str, warning: str) -> None:
    parsed = split_frontmatter(text)
    assert parsed.frontmatter == {}
    assert warning in parsed.warnings[0]


def test_no_frontmatter() -> None:
    parsed = split_frontmatter("# Only a body\n")
    assert (parsed.frontmatter, parsed.body_start, parsed.warnings) == ({}, 0, [])


def test_frontmatter_closed_with_dots() -> None:
    assert split_frontmatter("---\na: 1\n...\nbody").frontmatter == {"a": 1}


def test_frontmatter_aliases() -> None:
    text = "---\na: &x [1, 2]\nb: *x\nbase: &m {k: v}\nc:\n  <<: *m\n  z: 1\n---\nbody"
    parsed = split_frontmatter(text)
    assert parsed.frontmatter == {
        "a": [1, 2],
        "b": [1, 2],
        "base": {"k": "v"},
        "c": {"k": "v", "z": 1},
    }
    assert parsed.warnings == []


def nested(first: str, item: str) -> str:
    """Six levels of ten aliases each: a million values, enough to notice, not to harm."""
    lines = [f"a0: &a0 {first}"]
    lines += [f"a{i}: &a{i} " + item % ", ".join([f"*a{i - 1}"] * 10) for i in range(1, 7)]
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("header", "warning"),
    [
        (nested("x", "[%s]"), "aliases repeat too much at line 7"),
        (nested("{k: v}", "{<<: [%s]}"), "aliases repeat too much at line 7"),
        (
            f"s: &s {'x' * 5000}\nl: [{', '.join(['*s'] * 100)}]",
            "aliases repeat too much at line 3",
        ),
        ("a: &a [*a]", "does not parse at line 2"),
    ],
    ids=["lists", "merge keys", "one long string", "itself"],
)
def test_frontmatter_aliases_that_repeat_too_much(header: str, warning: str) -> None:
    parsed = split_frontmatter(f"---\n{header}\n---\nbody")
    assert parsed.frontmatter == {}
    assert parsed.warnings == [f"frontmatter {warning}; ignored"]
    assert parsed.body_start == len(header) + 9


def test_title_rules() -> None:
    text = "---\nx: 1\n---\nintro\n# First H1\n## Sub\n"
    start = split_frontmatter(text).body_start
    assert title_of({"title": " Given "}, text, start, "d1") == "Given"
    assert title_of({"title": ""}, text, start, "d1") == "First H1"
    assert title_of({}, "no heading\n", 0, "d1") == "d1"


def test_count_lines() -> None:
    assert [count_lines(t) for t in ["", "a", "a\n", "a\nb", "a\nb\n", "\n"]] == [0, 1, 1, 2, 2, 1]


def test_hashes_match_the_spec() -> None:
    assert normalise_text("a\r\nb\rc") == "a\nb\nc"
    assert content_hash("a\r\nb") == hashlib.sha256(b"a\nb").hexdigest()
    body = '{"aliases":null,"metadata":{"a":"\xe9","b":1},"pages":null,"source":null}'
    assert payload_hash({"b": 1, "a": "\xe9"}, None, None, None) == (
        hashlib.sha256(body.encode()).hexdigest()
    )


def test_generic_profile() -> None:
    d = derive(BUILTIN["generic"], {"title": "T", "tags": "one", "date": "2024-05-06T10:00"})
    assert d.fields == {"title": "T", "tags": ["one"], "date": "2024-05-06"}
    assert d.problems == []


def test_scientific_profile() -> None:
    meta = {
        "year": "1996",
        "authors": ["Hamacher K", "Liko D"],
        "card": {"topics": ["electroweak"], "detectors": "VD"},
        "doi": " https://doi.org/10.1016/S0370-2693(96)00001-X ",
        "arxiv": "arXiv:hep-ex/9601001v2",
        "report_numbers": ["cern-ppe/96-001", "delphi  96-12  phys 590"],
    }
    d = derive(BUILTIN["scientific"], meta)
    assert d.fields["year"] == 1996
    assert d.fields["topics"] == ["electroweak"]
    assert d.fields["detectors"] == ["VD"]
    assert d.aliases == {
        ("doi", "10.1016/s0370-2693(96)00001-x"),
        ("arxiv", "hep-ex/9601001"),
        ("report", "CERN-PPE/96-001"),
        ("report", "DELPHI 96-12 PHYS 590"),
    }


def test_type_problems_are_collected() -> None:
    d = derive(BUILTIN["scientific"], {"year": "ninety-six", "title": 5, "authors": [{"x": 1}]})
    assert len(d.problems) == 3
    assert "year" not in d.fields


def test_payload_aliases() -> None:
    d = payload_aliases(BUILTIN["scientific"], ["DOI:10.1/ABC", "inspire: 123 ", "bad"])
    assert ("inspire", "123") in d.aliases
    assert ("DOI", "10.1/ABC") in d.aliases  # undeclared scheme (case matters): as given
    assert d.problems == ["alias 'bad': expected scheme:value"]
    assert payload_aliases(BUILTIN["scientific"], ["doi:10.1/ABC"]).aliases == {("doi", "10.1/abc")}


def test_normalise_steps() -> None:
    assert normalise(["collapse_space", "upper"], " a  b ") == "A B"
    assert normalise(["replace:[0-9]+:#"], "v12x3") == "v#x#"
    with pytest.raises(ValueError, match="unknown"):
        normalise(["shout"], "x")
