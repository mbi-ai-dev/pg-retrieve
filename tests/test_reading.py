"""Outline, bounded reads, chunks and listings, over HTTP and MCP (docs/spec.md 4.4, 4.9, 11.4)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import HOST, Cli, h, token_for

from pg_retrieve import reading
from pg_retrieve.documents import outline
from pg_retrieve.documents.parse import split_frontmatter
from pg_retrieve.documents.positions import Positions

COLL = "delphi/notes"
OTHER = "delphi/theses"

FRONT = """---
title: B lifetime study
year: 1995
kind: note
languages: [en]
doi: 10.1000/ABC/7
card:
  summary: |
    Measures the b lifetime
    with vertex detector data.
  topics: [b physics]
authors: [A1, A2, A3, A4, A5, A6, A7, A8, A9, A10, A11, A12]
---
"""
BODY = """A preamble paragraph before any heading.

# 1 Introduction

Intro text line one.
Intro text line two.

## 1.1 Motivation

Why we measure the lifetime.

# 2 Results

The result is 1.5 ps.
"""
TEXT = FRONT + BODY
LINES = TEXT.split("\n")


def line_of(fragment: str) -> int:
    return next(i for i, line in enumerate(LINES, 1) if fragment in line)


# without a database -------------------------------------------------------------------------


def test_outline_tree() -> None:
    tree = outline.build(TEXT, split_frontmatter(TEXT).body_start)
    assert [(n["number"], n["title"], n["level"]) for n in tree] == [
        (None, None, 0),
        ("1", "1 Introduction", 1),
        ("2", "2 Results", 1),
    ]
    intro = tree[1]
    assert [c["title"] for c in intro["children"]] == ["1.1 Motivation"]
    assert intro["end"] == TEXT.index("# 2 Results")
    assert intro["own_end"] == TEXT.index("## 1.1 Motivation")
    at = TEXT.index("Why we measure")
    assert outline.path_at(tree, at) == ["1 Introduction", "1.1 Motivation"]
    assert outline.path_at(tree, TEXT.index("A preamble")) == []


def test_positions() -> None:
    pos = Positions("a\nbb\nccc\n", [{"page": 1, "start": 0}, {"page": 2, "start": 5}])
    assert pos.total_lines == 3
    assert (pos.line_start(2), pos.line_end(2)) == (2, 5)
    assert pos.line_end(3) == 9
    assert pos.page_range(2, 2) == (5, 9)
    assert pos.page_range(3, 3) is None


def test_positions_unknown_stretches() -> None:
    """A null page is bounded by its known neighbours (9.2); ranges widen, never guess."""
    text = "x" * 100
    pages: list[dict[str, int | None]] = [
        {"page": None, "start": 0},
        {"page": 3, "start": 10},
        {"page": None, "start": 30},
        {"page": 6, "start": 50},
        {"page": None, "start": 70},
    ]
    pos = Positions(text, pages)
    assert pos.known == [3, 6]
    assert pos.page_bounds(5) == (None, 2)  # leading stretch: no lower bound
    assert pos.page_bounds(40) == (3, 5)  # between 3 and 6: 3 to 5
    assert pos.page_bounds(80) == (6, None)  # trailing stretch: no upper bound
    assert pos.span(12, 20)[2:] == (3, 3)
    assert pos.span(35, 40)[2:] == (3, 5)  # a chunk inside the stretch
    assert pos.span(20, 55)[2:] == (3, 6)
    assert pos.span(5, 15)[2:] == (None, None)  # the lower bound is unknown
    assert pos.span(60, 80)[2:] == (None, None)  # the upper bound is unknown
    # a page read takes in every stretch that may hold its pages (4.9)
    assert pos.page_range(3, 3) == (10, 50)
    assert pos.page_range(4, 5) == (30, 50)
    assert pos.page_range(6, 6) == (50, 100)
    assert pos.page_range(9, 9) == (70, 100)  # may lie in the trailing stretch
    assert pos.page_range(1, 1) == (0, 10)


def test_positions_gap_without_stretch() -> None:
    """Known pages with a gap: the missing page is absent, not on its neighbour."""
    pos = Positions("x" * 30, [{"page": 3, "start": 0}, {"page": 5, "start": 10}])
    assert pos.page_range(4, 4) is None
    assert pos.page_range(3, 3) == (0, 10)  # ends where page 5 begins, not at the end
    assert pos.page_range(1, 2) is None


# HTTP ---------------------------------------------------------------------------------------


@pytest.fixture
def corpus(client: TestClient, root: str) -> str:
    for name in (COLL, OTHER):
        r = client.post(
            "/collections", json={"name": name, "profile": "scientific@latest"}, headers=h(root)
        )
        assert r.status_code == 201, r.text
    pages = [{"page": 1, "start": 0}, {"page": 2, "start": TEXT.index("# 2 Results")}]
    put(client, root, COLL, "b-life", TEXT, pages=pages)
    put(client, root, COLL, "charm", "---\nyear: 1997\nkind: paper\n---\n# Charm\n\nCharm.\n")
    put(client, root, OTHER, "charm", "# Charm thesis\n\nA thesis on charm.\n")
    return root


def put(client: TestClient, token: str, coll: str, doc_id: str, text: str, **extra: Any) -> None:
    r = client.put(
        f"/collections/{coll}/documents/{doc_id}", json={"text": text, **extra}, headers=h(token)
    )
    assert r.status_code == 200, r.text


def get(client: TestClient, token: str, path: str, **params: Any) -> Any:
    return client.get(path, params=params, headers=h(token))


@pytest.mark.db
def test_outline(client: TestClient, corpus: str) -> None:
    r = get(client, corpus, f"/collections/{COLL}/documents/b-life/outline")
    assert r.status_code == 200, r.text
    o = r.json()
    assert (o["title"], o["origin"]) == ("B lifetime study", "api")
    assert o["summary"] == "Measures the b lifetime with vertex detector data."
    assert o["metadata"]["authors"] == {"first": [f"A{i}" for i in range(1, 11)], "count": 12}
    assert o["total_lines"] == len(LINES) - 1  # the final newline ends the last line
    assert o["created_by"] == "root"
    pre, intro, results = o["sections"]
    assert pre["title"] is None
    assert pre["lines"] == [line_of("A preamble"), line_of("# 1 Introduction") - 1]
    assert intro["number"] == "1"
    assert intro["lines"] == [line_of("# 1 Introduction"), line_of("# 2 Results") - 1]
    assert intro["pages"] == [1, 1]
    assert results["pages"] == [2, 2]
    assert intro["children"][0]["title"] == "1.1 Motivation"
    every = [c for s in (pre, intro, intro["children"][0], results) for c in s["chunks"]]
    assert every  # each chunk under the section it reads
    assert "doi:10.1000/abc/7" in o["aliases"]
    by_alias = get(client, corpus, f"/collections/{COLL}/documents/doi:10.1000/abc/7/outline")
    assert by_alias.json()["doc_id"] == "b-life"  # an alias with "/" in the path


@pytest.mark.db
def test_bounded_reads(client: TestClient, corpus: str) -> None:
    path = f"/collections/{COLL}/documents/b-life"
    r = get(client, corpus, path, section="1").json()
    assert r["lines"] == [line_of("# 1 Introduction"), line_of("# 2 Results") - 1]
    assert "Why we measure" in r["text"]
    assert (r["heading_path"], r["truncated"], r["next"]) == (["1 Introduction"], False, None)
    r = get(client, corpus, path, section=["Introduction", "Motivation"]).json()
    assert r["heading_path"] == ["1 Introduction", "1.1 Motivation"]
    r = get(client, corpus, path, section="Results", numbered=True).json()
    first = line_of("# 2 Results")
    assert r["text"].split("\n")[0] == f"{first}\t# 2 Results"
    r = get(client, corpus, path, pages="2-2").json()
    assert (r["lines"][0], r["pages"]) == (first, [2, 2])
    r = get(client, corpus, path, lines="3-4").json()
    assert r["text"] == "\n".join(LINES[2:4])
    r = get(client, corpus, path, section="9")
    assert (r.status_code, r.json()["detail"]["available"]) == (404, ["1", "1.1", "2"])
    r = get(client, corpus, path, lines="500-501")
    assert (r.status_code, r.json()["error"]) == (422, "out_of_range")
    r = get(client, corpus, f"/collections/{COLL}/documents/charm", pages="1-1")
    assert r.json()["error"] == "no_pages"
    r = get(client, corpus, path, pages="3-3")
    assert (r.status_code, r.json()["detail"]["pages"]) == (404, [1, 2])
    whole = get(client, corpus, path).json()  # no selector: the document with metadata
    assert whole["text"] == TEXT
    assert whole["metadata"]["year"] == 1995


@pytest.mark.db
def test_reads_are_capped_and_continue(client: TestClient, corpus: str) -> None:
    path = f"/collections/{COLL}/documents/b-life"
    seen: list[str] = []
    r = get(client, corpus, path, max_chars=120).json()
    while True:
        assert len(r["text"]) <= 120 or r["line_cut"]
        seen.append(r["text"])
        if r["next"] is None:
            break
        nxt = r["next"]["lines"]
        r = get(client, corpus, path, max_chars=120, lines=f"{nxt['from']}-{nxt['to']}").json()
    assert "\n".join(seen) == TEXT.rstrip("\n")  # every line once, in order
    long_line = "x" * 50
    put(client, corpus, COLL, "wide", f"# W\n\n{long_line}\nend\n")
    r = get(client, corpus, f"/collections/{COLL}/documents/wide", lines="3-4", max_chars=10)
    body = r.json()
    assert (body["text"], body["line_cut"], body["next"]) == (
        "x" * 10, True, {"lines": {"from": 4, "to": 4}},
    )  # fmt: skip


@pytest.mark.db
def test_chunks(client: TestClient, corpus: str, run_cli: Cli) -> None:
    o = get(client, corpus, f"/collections/{COLL}/documents/b-life/outline").json()
    ids = [c for s in o["sections"] for c in s["chunks"]]
    r = get(client, corpus, f"/chunks/{ids[0]}", fields="year,source")
    assert r.status_code == 200, r.text
    c = r.json()
    assert (c["collection"], c["doc_id"], c["prev"]) == (COLL, "b-life", None)
    assert c["fields"] == {"year": 1995, "source": None}
    assert c["text"].rstrip("\n") == "\n".join(LINES[c["lines"][0] - 1 : c["lines"][1]])
    if c["next"]:
        assert get(client, corpus, f"/chunks/{c['next']}").json()["prev"] == ids[0]
    snip = get(client, corpus, f"/chunks/{ids[0]}", text="snippet").json()
    assert "snippet" in snip
    assert "text" not in snip
    outsider = token_for(run_cli, "eve")
    assert get(client, outsider, f"/chunks/{ids[0]}").status_code == 404
    assert get(client, corpus, "/chunks/cnope").status_code == 404
    put(client, corpus, COLL, "b-life", TEXT.replace("1.5 ps", "1.6 ps"))
    r = get(client, corpus, f"/chunks/{ids[-1]}")
    assert r.status_code == 410, r.text
    gone = r.json()["detail"]
    assert (gone["doc_id"], gone["collection"]) == ("b-life", COLL)
    assert gone["from_version"] != gone["version"]


@pytest.mark.db
def test_list_documents(client: TestClient, corpus: str) -> None:
    def lst(**body: Any) -> Any:
        return client.post("/documents:list", json=body, headers=h(corpus))

    r = lst(collections=[COLL], sort="-year")
    assert r.status_code == 200, r.text
    docs = r.json()["documents"]
    assert [d["doc_id"] for d in docs] == ["charm", "b-life"]
    assert docs[1]["fields"] == {"year": 1995, "kind": "note", "languages": ["en"]}
    assert docs[1]["summary"] == "Measures the b lifetime with vertex detector data."
    assert [d["doc_id"] for d in lst(filters={"kind": "note"}).json()["documents"]] == ["b-life"]
    page = lst(limit=2).json()
    assert [(d["collection"], d["doc_id"]) for d in page["documents"]] == [
        (COLL, "b-life"), (COLL, "charm"),
    ]  # fmt: skip
    rest = lst(limit=2, cursor=page["next"]).json()
    assert ([(d["collection"], d["doc_id"]) for d in rest["documents"]], rest["next"]) == (
        [(OTHER, "charm")], None,
    )  # fmt: skip
    assert lst(limit=2, cursor=page["next"], sort="title").json()["error"] == "invalid"
    assert lst(sort="authors").status_code == 422
    assert lst(fields=["nope"]).json()["error"] == "invalid_field"


@pytest.mark.db
def test_list_collections_detail(client: TestClient, corpus: str) -> None:
    r = get(client, corpus, "/collections", detail="true")
    colls = {c["name"]: c for c in r.json()["collections"]}
    notes = colls[COLL]
    assert (notes["documents"], notes["role"]) == (2, "admin")
    assert notes["index"]["chunker"] == "markdown"
    assert notes["index"]["fingerprint"] is None
    assert notes["fields"]["kind"] == {"type": "keyword", "examples": ["note", "paper"]}
    assert notes["fields"]["year"] == {"type": "int", "range": [1995, 1997]}
    assert notes["fields"]["languages"]["examples"] == ["en"]
    assert notes["fields"]["authors"] == {"type": "person[]"}
    assert "doi" in notes["aliases"]
    assert "documents" not in get(client, corpus, "/collections").json()["collections"][0]


# MCP ----------------------------------------------------------------------------------------

MCP = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}


def tool(client: TestClient, token: str, name: str, **arguments: Any) -> dict[str, Any]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}  # fmt: skip
    r = client.post(f"{HOST}/mcp", json=body, headers={**MCP, **h(token)})
    assert r.status_code == 200, r.text
    result: dict[str, Any] = r.json()["result"]
    return result


def test_section_sent_as_a_number() -> None:
    text = "".join(f"# {n} T{n}\n\nText.\n\n" for n in ("1", "4.1", "4.2", "4.2.1", "4.10", "5.30"))
    tree = outline.build(text, 0)

    def find(number: float) -> str:
        want = reading.selector({"section": number}).section
        assert want is not None
        return str(reading._find_section(tree, want)["number"])

    assert [find(1), find(1.0), find(4.2), find(5.3)] == ["1", "1", "4.2", "5.30"]
    with pytest.raises(reading.ReadingError, match=r"4\.1 or 4\.10"):  # JSON cannot tell them apart
        find(4.1)
    with pytest.raises(reading.ReadingError, match="no section 7"):
        find(7)
    with pytest.raises(reading.ReadingError):
        reading.selector({"section": True})


def test_section_numbers_in_a_list() -> None:
    text = "# 7 Alignment\n\n## 7.2. Method\n\n### 7.2.2 Internal\n\nText.\n\n# 8 Results\n"
    tree = outline.build(text, 0)

    def find(*section: str) -> str:
        want = reading.selector({"section": list(section)}).section
        assert want is not None
        return str(reading._find_section(tree, want)["title"])

    assert find("7.2.2") == find("Internal") == "7.2.2 Internal"  # one element, as if alone
    assert find("7", "7.2") == find("7", "Method") == find("Alignment", "7.2.") == "7.2. Method"
    with pytest.raises(reading.ReadingError, match=r"one section per call: give 7\.2\.2 or 8"):
        find("7.2.2", "8")
    for missing in (("9",), ("7.2.2", "9"), ("8", "Method")):
        with pytest.raises(reading.ReadingError, match="no section"):
            find(*missing)


@pytest.mark.db
def test_mcp_reading_tools(client: TestClient, corpus: str) -> None:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    names = {t["name"] for t in client.post(f"{HOST}/mcp", json=body, headers={**MCP, **h(corpus)})
             .json()["result"]["tools"]}  # fmt: skip
    assert names == {"search", "list_collections", "list_documents", "outline",
                     "get_document", "get_chunk"}  # fmt: skip

    res = tool(client, corpus, "get_document", doc_id="b-life", section="2")
    assert res["isError"] is False
    head, text = (b["text"] for b in res["content"])
    assert "text" not in json.loads(head)
    assert text == f"{line_of('# 2 Results')}\t# 2 Results\n{line_of('# 2 Results') + 1}\t\n" \
        f"{line_of('The result')}\tThe result is 1.5 ps."  # fmt: skip
    assert res["structuredContent"]["text"] == text
    assert tool(client, corpus, "get_document", doc_id="b-life", section=2) == res
    assert tool(client, corpus, "get_document", doc_id="b-life", section=["2"]) == res
    for bad in (True, 9, ["1.1", "2"]):
        assert tool(client, corpus, "get_document", doc_id="b-life", section=bad)["isError"] is True
    sub = tool(client, corpus, "get_document", doc_id="b-life", section=1.1)
    assert "## 1.1 Motivation" in sub["structuredContent"]["text"]

    http = get(client, corpus, f"/collections/{COLL}/documents/b-life/outline").json()
    mcp = tool(client, corpus, "outline", doc_id="b-life")["structuredContent"]
    assert mcp == http  # the same body over both interfaces

    res = tool(client, corpus, "outline", doc_id="charm")
    assert res["isError"] is True
    assert res["content"][0]["text"].startswith("ambiguous: ")
    res = tool(client, corpus, "outline", doc_id="charm", collection=OTHER)
    assert res["structuredContent"]["title"] == "Charm thesis"
    res = tool(client, corpus, "get_document", doc_id="b-life", lines={"from": 1}, section="1")
    assert res["content"][0]["text"].startswith("invalid: ")

    chunk = http["sections"][0]["chunks"][0]
    assert tool(client, corpus, "get_chunk", chunk_id=chunk)["structuredContent"]["doc_id"] == (
        "b-life"
    )
    listed = tool(client, corpus, "list_documents", collections=[OTHER])["structuredContent"]
    assert [d["doc_id"] for d in listed["documents"]] == ["charm"]
    colls = tool(client, corpus, "list_collections", collections=["delphi/*"])
    assert [c["name"] for c in colls["structuredContent"]["collections"]] == [COLL, OTHER]


def test_read_unknown_stretch(client: TestClient, corpus: str) -> None:
    """Pages 1 and 3 known, the stretch between them unknown: page 2 reads the stretch."""
    text = "# A\n\nPage one.\n\n# B\n\nSomewhere.\n\n# C\n\nPage three.\n"
    pages = [
        {"page": 1, "start": 0},
        {"page": None, "start": text.index("# B")},
        {"page": 3, "start": text.index("# C")},
    ]
    put(client, corpus, COLL, "stretch", text, pages=pages)
    path = f"/collections/{COLL}/documents/stretch"
    r = get(client, corpus, path, pages="2-2").json()
    assert r["text"] == "# B\n\nSomewhere.\n"
    assert r["pages"] == [1, 2]
    r = get(client, corpus, path, pages="3-3").json()
    assert (r["text"], r["pages"]) == ("# C\n\nPage three.", [3, 3])
    o = get(client, corpus, f"{path}/outline").json()
    assert [n["pages"] for n in o["sections"]] == [[1, 1], [1, 2], [3, 3]]
    assert o["total_pages"] == 3
