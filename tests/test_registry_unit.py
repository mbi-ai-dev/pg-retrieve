from __future__ import annotations

from pg_retrieve.profiles import BUILTIN
from pg_retrieve.registry import content_hash, validate_lexicon, validate_profile

LEXICON = {
    "version": "1",
    "greek": {"α": "alpha"},
    "latex_greek": ["alpha"],
    "subscripts": ["had"],
    "pairs": {"e": "e", "μ": "mu"},
    "particles": "ZWBDKH",
    "charges": {"+": "p", "-": "m"},
    "units": ["GeV"],
    "aliases": {"alphasx": ["strong coupling constant"], "sqrtsx": ["/s\\*\\*\\(1/2\\)/"]},
}


def test_lexicon_shape() -> None:
    assert validate_lexicon(LEXICON, service=True) == []
    assert validate_lexicon({"greek": {"α": 1}, "extra": []}, service=True) == [
        "unknown section 'extra'",
        "greek: must map strings to strings",
    ]
    assert validate_lexicon({"units": "GeV"}, service=True) == ["units: must be a list of strings"]


def test_lexicon_regexes() -> None:
    assert validate_lexicon(LEXICON, service=False) == [
        "aliases.sqrtsx: regexes only from service administrators"
    ]
    bad = {"aliases": {"x": ["/(unclosed/"]}}
    assert "does not compile" in validate_lexicon(bad, service=True)[0]
    assert validate_lexicon({"aliases": {"x": ["/"]}}, service=False) == []  # not a regex


def test_profile_shape() -> None:
    assert validate_profile(BUILTIN["scientific"], service=True) == []
    assert validate_profile({"wiki": {"anything": 1}}, service=False) == []
    problems = validate_profile(
        {
            "fields": {
                "Year": {"type": "int"},
                "x": {"type": "float"},
                "y": {"type": "int", "z": 1},
            },
            "aliases": {"doi": {"normalise": ["shout"]}},
        },
        service=False,
    )
    assert problems == [
        "fields.Year: names are lowercase letters, digits and _",
        "fields.x: type must be one of keyword, keyword[], int, date, person[], text",
        "fields.y: only 'type' and a 'from' path",
        "aliases.doi: unknown step 'shout'",
    ]


def test_profile_regex_steps_only_in_service_scope() -> None:
    assert validate_profile(BUILTIN["scientific"], service=False) == [
        "aliases.arxiv: replace: steps only in service profiles"
    ]


def test_hash_ignores_key_order() -> None:
    assert content_hash({"a": 1, "b": [2]}) == content_hash({"b": [2], "a": 1})
