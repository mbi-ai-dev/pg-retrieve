"""Malformed input is refused or reported, never a 500 (docs/spec.md 2.6, 7.2, 10.2, 11.1)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import h, make_collection
from test_mcp import rpc

from pg_retrieve import normalising, plain
from pg_retrieve.client import Client, content_hash, normalise_text
from pg_retrieve.client.ingest import ingest
from pg_retrieve.documents.parse import split_frontmatter
from pg_retrieve.profiles import coerce
from pg_retrieve.registry import validate_lexicon, validate_profile

COLL = "a/b"
DOC = f"/collections/{COLL}/documents/x"
NUL, SURROGATE = "\\u0000", "\\ud800"  # as JSON escapes

# frontmatter (#85, #95) --------------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    ["d: 1995-00-00", 'd: !!int ""', "d: !!timestamp x", "d: &a [*a]", "d: " + "[" * 2000],
)
def test_unreadable_frontmatter_is_a_warning(header: str) -> None:
    parsed = split_frontmatter(f"---\nt: 1\n{header}\n---\nbody")
    assert parsed.frontmatter == {}
    assert "does not parse" in parsed.warnings[0]


@pytest.mark.parametrize(
    "value",
    [".nan", "-.inf", "!!binary aGk=", "!!set {a}", r'"\0"', r'"\ud800"', "0x" + "f" * 9999],
)
def test_values_json_cannot_hold_are_left_out(value: str) -> None:
    parsed = split_frontmatter(f"---\nt: 1\nm: {{d: {value}, l: [1, {value}]}}\n---\nbody")
    assert parsed.frontmatter == {"t": 1, "m": {"l": [1]}}
    assert parsed.warnings == [
        "frontmatter values that cannot be stored were left out: m.d, m.l[1]"
    ]


def test_left_out_keys_and_many_values() -> None:
    parsed = split_frontmatter('---\n"a\\0": 1\nl: [.nan, .nan, .nan, .nan, .nan, .nan]\n---\n')
    assert parsed.frontmatter == {"l": []}
    assert parsed.warnings[0].endswith(r"a\x00, l[0], l[1], l[2], l[3] and 2 more")


def test_a_byte_order_mark_is_dropped() -> None:
    text = "\ufeff---\r\ntitle: x\r\n---\r\nbody"
    assert split_frontmatter(normalise_text(text)).frontmatter == {"title": "x"}
    assert content_hash(text) == content_hash("---\ntitle: x\n---\nbody")
    assert normalise_text("a\ufeffb") == "a\ufeffb"


# lexicons and profiles (#89, #90) ----------------------------------------------------------


def test_lexicon_tables_the_normaliser_cannot_use() -> None:
    body = {"greek": {"al": "alpha", "1": "one", "": "x"}, "aliases": {"t": ["ok", " "]}}
    assert validate_lexicon(body, service=True) == [
        "greek: 'al' is not a single letter",
        "greek: '1' is not a single letter",
        "greek: '' is not a single letter",
        "aliases.t: a phrase is empty",
    ]
    assert validate_lexicon(normalising.shipped("physics-lexicon"), service=False) == []


def test_a_sign_without_a_charge_stays() -> None:
    lexicon = {"particles": "B", "charges": {"+": "p"}}
    assert validate_lexicon(lexicon, service=True) == []
    norm = normalising.build("physics", lexicon)
    assert norm.split("the B0 meson and B+") == ("the B0 meson and  ", ["bp"])


@pytest.mark.parametrize(
    ("body", "problem"),
    [
        ({"search": "x"}, "search: only 'expand_prompt' and 'guidance'"),
        ({"search": []}, "search: only 'expand_prompt' and 'guidance'"),
        ({"search": {"prompt": "x"}}, "search: only 'expand_prompt' and 'guidance'"),
        ({"search": {"guidance": 1}}, "search.guidance: must be a string"),
        ({"search": {"expand_prompt": ["x"]}}, "search.expand_prompt: must be a string"),
        ({"search": {"guidance": "x" * 2001}}, "search.guidance: at most 2000 characters"),
        ({"aliases": {"doi": {"from": 1}}}, "aliases.doi.from: must be a metadata path"),
    ],
)
def test_malformed_profiles(body: dict[str, Any], problem: str) -> None:
    assert validate_profile(body, service=True) == [problem]


def test_profile_parts_that_work() -> None:
    search = {"guidance": "x" * 2000, "expand_prompt": None}
    assert validate_profile({"search": search}, service=True) == []
    assert validate_profile({"search": None}, service=True) == []
    bad = {"aliases": {"a": {"normalise": [r"replace:(v)[0-9]+$:\2"]}}}
    assert "the replacement does not work" in validate_profile(bad, service=True)[0]


def test_int_fields_fit_the_database() -> None:
    assert coerce("int", " 1996 ") == (1996, True)
    assert coerce("int", 2**63 - 1) == (2**63 - 1, True)
    for bad in (2**63, "9" * 30, "9" * 5000, "²", True):
        assert coerce("int", bad) == (None, False)


# what cannot be stored (#94) ---------------------------------------------------------------


def test_problems_name_the_place() -> None:
    assert (
        plain.problem({"a": [1, {"b": "x\ny\0"}], "c": 1.5}) == "a[1].b: a NUL character in line 2"
    )
    assert plain.problem({"a": {"b\ud800": 1}}) == "a: a lone surrogate in line 1 of a key"
    assert plain.problem([0.5, float("nan")]) == "[1]: a number that is not finite"
    assert plain.problem({"a": ["é", 1, None, True], "b": {}}) is None


@pytest.fixture
def token(client: TestClient, root: str) -> str:
    make_collection(client, root, COLL)
    return root


def send(client: TestClient, token: str, method: str, path: str, body: str | None = None) -> Any:
    headers = {**h(token), "content-type": "application/json"}
    return client.request(method, path, content=body, headers=headers)


@pytest.mark.db
def test_unstorable_input_is_422(client: TestClient, token: str) -> None:
    bodies = [
        ("PUT", DOC, f'{{"text": "a{NUL}"}}'),
        ("PUT", DOC, f'{{"text": "a{SURROGATE}"}}'),
        ("PUT", DOC, f'{{"text": "a", "metadata": {{"k": ["{NUL}"]}}}}'),
        ("PUT", DOC, f'{{"text": "a", "metadata": {{"{SURROGATE}": 1}}}}'),
        ("PUT", DOC, '{"text": "a", "metadata": {"k": NaN}}'),
        ("PUT", DOC, '{"text": "a", "source": {"k": 1e999}}'),
        ("POST", "/search", f'{{"query": "a{NUL}"}}'),
        ("POST", "/search", f'{{"query": "a{SURROGATE}"}}'),
        ("POST", "/search", f'{{"query": "a", "filters": {{"title": "{NUL}"}}}}'),
        ("POST", "/documents:list", f'{{"filters": {{"title": "{NUL}"}}}}'),
        ("POST", "/profiles/p", f'{{"x": "{NUL}"}}'),
        ("POST", "/profiles/p", '{"x": NaN}'),
        ("POST", "/lexicons/p", f'{{"units": ["{SURROGATE}"]}}'),
        ("POST", "/lexicons/check", f'{{"cases": {{"keep": ["{NUL}"]}}, "normaliser": "none"}}'),
        ("GET", f"{DOC}%00", None),
        ("DELETE", f"{DOC}%00", None),
        ("GET", "/chunks/%00", None),
        ("GET", "/profiles/a%00/latest", None),
        ("GET", f"/collections/{COLL}/documents?cursor=AA", None),
        ("GET", "/changes?collection=%00", None),
    ]
    for method, path, body in bodies:
        r = send(client, token, method, path, body)
        assert (r.status_code, r.json()["error"]) == (422, "invalid"), (method, path, body, r.text)
    r = send(client, token, "PUT", DOC, f'{{"text": "one\\ntwo{NUL}"}}')
    assert r.json()["detail"]["errors"][0]["message"] == "text: a NUL character in line 2"


@pytest.mark.db
def test_mcp_arguments_and_resources(client: TestClient, token: str) -> None:
    for name, arguments in (
        ("search", {"query": "a\0"}),
        ("outline", {"doc_id": "a\0"}),
        ("list_documents", {"filters": {"title": "\0"}}),
    ):
        r = rpc(client, token, "tools/call", {"name": name, "arguments": arguments})
        result = r.json()["result"]
        assert result["isError"]
        assert result["content"][0]["text"].startswith("invalid: ")
        assert "NUL character" in result["content"][0]["text"]
    r = rpc(client, token, "resources/read", {"uri": f"pg-retrieve://{COLL}/x%00"})
    assert "Unknown resource" in r.json()["error"]["message"]  # refused by the SDK


@pytest.mark.db
def test_odd_frontmatter_is_stored_with_a_warning(client: TestClient, token: str) -> None:
    for header in ("date: 1995-00-00", "tags: .nan"):
        body = json.dumps({"text": f"---\n{header}\n---\n# T\n"})
        r = send(client, token, "PUT", DOC, body)
        assert r.status_code == 200, r.text
        assert len(r.json()["warnings"]) == 1


@pytest.mark.db
def test_ingest_names_the_cause_and_reads_a_marked_file(
    client: TestClient, token: str, tmp_path: Path
) -> None:
    (tmp_path / "nul.md").write_bytes(b"# A\n\nx\0y\n")
    (tmp_path / "bom.md").write_bytes(b"\xef\xbb\xbf---\ntitle: Marked\n---\nbody\n")
    log = io.StringIO()
    http = Client("http://testserver", token, http=client)
    report = ingest(http, COLL, tmp_path, log=log)
    assert (report.uploaded, report.failed) == (1, 1)
    assert "text: a NUL character in line 3" in log.getvalue()
    doc = client.get(f"/collections/{COLL}/documents/bom", headers=h(token)).json()
    assert (doc["title"], doc["text"][:3]) == ("Marked", "---")
    assert ingest(http, COLL, tmp_path, log=log).unchanged == 1
