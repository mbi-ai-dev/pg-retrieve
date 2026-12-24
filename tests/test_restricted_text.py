"""Restricted text: who receives how much of a document (docs/spec.md 1.13).

Every way text leaves the service, over HTTP and MCP, for every kind of caller. MARK sits
far enough into each text that no limited snippet of these requests reaches it.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.testclient import TestClient
from helpers import HOST, Cli, h, token_for
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_core import to_jsonable_python

from pg_retrieve.access import StoredText, release
from pg_retrieve.auth.model import Caller, Role
from pg_retrieve.chat import Answer
from pg_retrieve.config import Config, RestrictedText

NOTES, PLAIN, HIDDEN = "kb/notes", "kb/plain", "vault"
MARK = "zanzibar"
FILLER = "The charm quark decays after a short flight in the vertex detector. " * 6
BODY = f"# Charm\n\n{FILLER}\n\nThe secret ending mentions {MARK} once.\n"
SOURCE = {"url": "https://example.org/record/1"}
MCP = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}
AGENT = "X-PGR-Agent-Token"


# without a database -------------------------------------------------------------------------


def who(**kw: Any) -> Caller:
    return Caller(1, "ann", frozenset(), 1, "t", None, None, False, **kw)


def test_stored_text_never_serialises() -> None:
    text = StoredText(MARK)
    assert MARK not in f"{text} {text!r}"
    with pytest.raises(ValueError, match=r".*"):
        jsonable_encoder({"text": text})
    with pytest.raises(ValueError, match=r".*"):
        to_jsonable_python({"text": text})
    with pytest.raises(TypeError):
        json.dumps({"text": text})


def test_release() -> None:
    cfg = RestrictedText(enabled=True, open=["cc-by"])
    text = StoredText(BODY)
    for fields in ({"rights": "publisher"}, {"rights": ["cc-by"]}, {"rights": "CC-BY"}, {}, None):
        assert release(cfg, who(), Role.READ, fields).full(text) is None
    assert release(cfg, who(), Role.READ, {"rights": "cc-by"}).full(text) == BODY
    assert release(cfg, who(), Role.WRITE, {}).full(text) == BODY
    assert release(cfg, who(full_text=True), Role.READ, {}).full(text) == BODY
    assert release(cfg, who(agent_token_id=7), Role.READ, {}).full(text) == BODY
    limited = release(cfg, who(), Role.READ, {"rights": "publisher"})
    assert limited.marks == {"rights": "publisher", "text_limited": True}
    assert len(limited.snippet(text, 1, 1000)["text"]) <= 200
    assert len(limited.snippet(text, 1, 50)["text"]) <= 50  # the smaller width holds
    off = release(RestrictedText(), who(), Role.READ, {})
    assert (off.full(text), off.marks) == (BODY, {})


def test_configuration() -> None:
    def cfg(**kw: Any) -> Config:
        return Config.model_validate({"access": {"restricted_text": kw}})

    with pytest.raises(ValueError, match="enabled needs open"):
        cfg(enabled=True)
    assert cfg(enabled=True, open=[]).access.restricted_text.open == []
    a, b = cfg(enabled=True, open=["cc0"]), cfg(enabled=True, open=["cc0", "cc-by"])
    assert a.config_hash != b.config_hash
    assert a.results_sections()["access"]["restricted_text"] == {
        "enabled": True, "field": "rights", "open": ["cc0"], "snippet_chars": 200,
    }  # fmt: skip


# the service --------------------------------------------------------------------------------


class Judge:
    """A rerank model that remembers what it was shown."""

    name = "small"

    def __init__(self) -> None:
        self.seen: list[str] = []

    async def complete(self, system: str, user: str, **kw: Any) -> Answer:
        self.seen.append(user)
        return Answer("Yes", [("Yes", -0.01), ("no", -5.0)])


@pytest.fixture
def judge() -> Judge:
    return Judge()


@pytest.fixture
def chats(judge: Judge) -> dict[str, Any]:
    return {"small": judge}


def config(enabled: bool) -> dict[str, Any]:
    return {
        "models": {
            "endpoints": {"gw": {"base_url": "http://unused"}},
            "chat": {"small": {"backend": "openai", "endpoint": "gw", "model": "m"}},
        },
        "search": {"rerank": {"model": "small"}},
        **(
            {"access": {"restricted_text": {"enabled": True, "open": ["cc-by"]}}} if enabled else {}
        ),
    }


@pytest.fixture
def config_overrides(request: pytest.FixtureRequest) -> dict[str, Any]:
    return config(getattr(request, "param", True))


OFF = pytest.mark.parametrize("config_overrides", [False], indirect=True, ids=["off"])


@pytest.fixture
def tokens(client: TestClient, run_cli: Cli, root: str) -> dict[str, str]:
    """The corpus and one token per kind of caller."""
    profile = {
        "fields": {"rights": {"type": "keyword"}, "title": {"type": "text"}},
        "listing": {"fields": ["rights"]},
    }
    r = client.post("/profiles/licensed", json=profile, headers=h(root))
    assert r.status_code < 300, r.text
    for name, prof in ((NOTES, "licensed"), (PLAIN, "generic"), (HIDDEN, "licensed")):
        r = client.post(
            "/collections", json={"name": name, "profile": f"{prof}@latest"}, headers=h(root)
        )
        assert r.status_code == 201, r.text
    rights = {"closed": "publisher", "open": "cc-by", "unknown": None}
    for doc_id, value in rights.items():
        put(client, root, NOTES, doc_id, {"rights": value} if value else {})
    put(client, root, PLAIN, "undeclared", {"rights": "cc-by"})
    put(client, root, HIDDEN, "vaulted", {"rights": "cc-by"})
    out = {
        "reader": token_for(run_cli, "ann"),
        "writer": token_for(run_cli, "wim"),
        "capped_writer": token_for(run_cli, "wim", "--ceiling", "read"),
        "full_reader": token_for(run_cli, "ann", "--full-text"),
        "agent": token_for(run_cli, "agent", "--full-text"),
        "plain_agent": token_for(run_cli, "agent"),
        "disabled_agent": token_for(run_cli, "gone", "--full-text"),
        "root": root,
    }
    run_cli("principal", "disable", "gone")
    run_cli("grant", "principal", "ann", "kb/*", "read")
    run_cli("grant", "principal", "wim", "kb/*", "write")
    run_cli("grant", "principal", "agent", HIDDEN, "read")
    return out


def put(client: TestClient, root: str, coll: str, doc_id: str, meta: dict[str, Any]) -> None:
    body = {"text": BODY, "metadata": {"title": doc_id, **meta}, "source": SOURCE}
    r = client.put(f"/collections/{coll}/documents/{doc_id}", json=body, headers=h(root))
    assert r.status_code == 200, r.text


def rpc(client: TestClient, headers: dict[str, str], method: str, **params: Any) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return client.post(f"{HOST}/mcp", json=body, headers={**MCP, **headers})


def tool(client: TestClient, headers: dict[str, str], name: str, **arguments: Any) -> Any:
    r = rpc(client, headers, "tools/call", name=name, arguments=arguments)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["isError"] is False, r.text
    return r


def chunk_ids(client: TestClient, root: str, coll: str, doc_id: str) -> list[str]:
    o = client.get(f"/collections/{coll}/documents/{doc_id}/outline", headers=h(root)).json()
    return [c for s in o["sections"] for c in s["chunks"]]


def ways_out(
    client: TestClient, root: str, headers: dict[str, str], coll: str, doc_id: str
) -> dict[str, Any]:
    """The response of every endpoint, tool and resource that can carry a document's text."""
    doc = f"/collections/{coll}/documents/{doc_id}"
    uri = f"pg-retrieve://{coll}/{doc_id}"
    (chunk,) = chunk_ids(client, root, coll, doc_id)
    find: dict[str, Any] = {"lex": ["charm"], "mode": "lex", "text": "full", "explain": True,
                            "fields": ["source"], "collections": [coll], "limit": 50}  # fmt: skip

    def http(path: str, **params: Any) -> Any:
        r = client.get(path, params=params, headers=headers)
        assert r.status_code == 200, r.text
        return r

    out = {
        "whole": http(doc),
        "lines": http(doc, lines="1-9"),
        "section": http(doc, section="Charm"),
        "max_chars": http(doc, max_chars=5000, numbered=True),
        "chunk": http(f"/chunks/{chunk}", fields="source"),
        "search": client.post("/search", json=find, headers=headers),
        "mcp get_document": tool(client, headers, "get_document", doc_id=doc_id, collection=coll),
        "mcp get_document lines": tool(
            client, headers, "get_document", doc_id=doc_id, collection=coll, lines={"from": 1}
        ),
        "mcp get_chunk": tool(client, headers, "get_chunk", chunk_id=chunk),
        "mcp search": tool(client, headers, "search", **find),
        "resource": rpc(client, headers, "resources/read", uri=uri),
        "resource section": rpc(client, headers, "resources/read", uri=f"{uri}?section=Charm"),
    }
    assert all(r.status_code == 200 for r in out.values())
    return out


def body_of(name: str, r: Any, doc_id: str) -> dict[str, Any]:
    data = r.json()
    if name.startswith("mcp"):
        data = data["result"]["structuredContent"]
    if name.endswith("search"):
        (data,) = [x for x in data["hits"] if x["doc_id"] == doc_id]
    out: dict[str, Any] = data
    return out


def check(client: TestClient, tokens: dict[str, str], headers: dict[str, str], coll: str,
          doc_id: str, rights: str | None, limited: bool) -> None:  # fmt: skip
    for name, r in ways_out(client, tokens["root"], headers, coll, doc_id).items():
        text = json.dumps(body_of(name, r, doc_id)) if name.endswith("search") else r.text
        assert (MARK not in text) is limited, f"{name}: {text}"
        if name.startswith("resource"):
            continue  # Markdown, without fields
        body = body_of(name, r, doc_id)
        assert (body["rights"], body["text_limited"]) == (rights, limited), name
        if limited and ("search" in name or "chunk" in name):
            assert "text" not in body, name
            assert 0 < len(body["snippet"]["text"]) <= 200, name


CLOSED = [(NOTES, "closed", "publisher"), (NOTES, "unknown", None), (PLAIN, "undeclared", None)]


@pytest.mark.db
def test_reader_is_limited(client: TestClient, tokens: dict[str, str]) -> None:
    for coll, doc_id, rights in CLOSED:
        check(client, tokens, h(tokens["reader"]), coll, doc_id, rights, limited=True)
    check(client, tokens, h(tokens["reader"]), NOTES, "open", "cc-by", limited=False)


@pytest.mark.db
@pytest.mark.parametrize("caller", ["writer", "full_reader", "root", "reader+agent"])
def test_who_reads_in_full(client: TestClient, tokens: dict[str, str], caller: str) -> None:
    bearer, _, agent = caller.partition("+")
    headers = {**h(tokens[bearer]), **({AGENT: tokens[agent]} if agent else {})}
    for coll, doc_id, rights in CLOSED:
        check(client, tokens, headers, coll, doc_id, rights, limited=False)


@pytest.mark.db
def test_a_writers_read_only_token_is_limited(client: TestClient, tokens: dict[str, str]) -> None:
    check(client, tokens, h(tokens["capped_writer"]), NOTES, "closed", "publisher", limited=True)


@pytest.mark.db
def test_limited_read_describes_the_document(client: TestClient, tokens: dict[str, str]) -> None:
    ann = h(tokens["reader"])
    doc = f"/collections/{NOTES}/documents/closed"
    whole = client.get(doc, headers=ann).json()
    assert (whole["text"], whole["source"]) == (None, SOURCE)
    assert whole["metadata"]["rights"] == "publisher"
    part = client.get(doc, params={"lines": "3-4", "max_chars": 1}, headers=ann).json()
    assert (part["text"], part["lines"], part["next"]) == (None, [3, 4], None)
    assert part["total_lines"] == BODY.count("\n")
    assert (part["source"], part["heading_path"]) == (SOURCE, ["Charm"])
    assert part["metadata"]["title"] == "closed"
    # one block of JSON over MCP, with no text block that says "None"
    r = tool(client, ann, "get_document", doc_id="closed", lines={"from": 3, "count": 2})
    (block,) = r.json()["result"]["content"]
    assert json.loads(block["text"]) == part
    r = rpc(client, ann, "resources/read", uri=f"pg-retrieve://{NOTES}/closed")
    note = r.json()["result"]["contents"][0]["text"]
    assert "`closed`" in note
    assert "Rights: publisher" in note
    assert SOURCE["url"] in note
    # selectors fail as they do for anyone, without quoting text
    r = client.get(doc, params={"section": "9"}, headers=ann)
    assert (r.status_code, r.json()["error"]) == (404, "no_section")
    assert MARK not in r.text


@pytest.mark.db
def test_listings_and_outline_are_unchanged(client: TestClient, tokens: dict[str, str]) -> None:
    ann, wim = h(tokens["reader"]), h(tokens["writer"])
    path = f"/collections/{NOTES}/documents/closed/outline"
    outline = client.get(path, headers=ann)
    assert outline.json() == client.get(path, headers=wim).json()
    assert "text_limited" not in outline.json()
    for r in (
        outline,
        client.post("/documents:list", json={}, headers=ann),
        client.get(f"/collections/{NOTES}/documents", headers=ann),
        client.get("/changes", headers=ann),
        client.get("/collections", params={"detail": "true"}, headers=ann),
        client.get(f"/collections/{NOTES}/index/documents", headers=ann),
        rpc(client, ann, "resources/list"),
    ):
        assert r.status_code == 200, r.text
        assert MARK not in r.text


@pytest.mark.db
def test_a_superseded_chunk_quotes_no_text(client: TestClient, tokens: dict[str, str]) -> None:
    (old,) = chunk_ids(client, tokens["root"], NOTES, "closed")
    body = {"text": BODY + "More.\n", "metadata": {"title": "closed", "rights": "publisher"}}
    path = f"/collections/{NOTES}/documents/closed"
    assert client.put(path, json=body, headers=h(tokens["root"])).status_code == 200
    r = client.get(f"/chunks/{old}", headers=h(tokens["reader"]))
    assert r.status_code == 410
    assert MARK not in r.text


# the agent token ----------------------------------------------------------------------------


@pytest.mark.db
@pytest.mark.parametrize("agent", ["plain_agent", "disabled_agent", "unknown", "jwt", "empty"])
def test_bad_agent_tokens_are_401(client: TestClient, tokens: dict[str, str], agent: str) -> None:
    bad = {"unknown": "pgr_" + "A" * 43, "jwt": "a.b.c", "empty": ""}
    for bearer in ("reader", "writer"):  # also where the bearer alone would do
        headers = {**h(tokens[bearer]), AGENT: tokens.get(agent, bad.get(agent, ""))}
        for r in (
            client.get("/me", headers=headers),
            client.get(f"/collections/{NOTES}/documents/open", headers=headers),
            rpc(client, headers, "tools/list"),
        ):
            assert r.status_code == 401, r.text
            assert r.json()["detail"] == {"header": AGENT}
            assert r.headers["www-authenticate"] == "Bearer"  # the bearer token is fine


@pytest.mark.db
def test_a_revoked_agent_token_is_401(
    client: TestClient, tokens: dict[str, str], conn: Any, schema: str
) -> None:
    headers = {**h(tokens["reader"]), AGENT: tokens["agent"]}
    assert client.get("/me", headers=headers).status_code == 200
    conn.execute(f"UPDATE {schema}.tokens SET revoked_at = now() WHERE full_text")
    assert client.get("/me", headers=headers).status_code == 401


@pytest.mark.db
def test_an_agent_token_alone_authenticates_nobody(
    client: TestClient, tokens: dict[str, str]
) -> None:
    for headers in ({AGENT: tokens["agent"]}, {AGENT: tokens["agent"], **h("pgr_" + "A" * 43)}):
        assert client.get("/me", headers=headers).status_code == 401
        assert rpc(client, headers, "tools/list").status_code == 401


@pytest.mark.db
def test_an_agent_token_adds_no_collection(client: TestClient, tokens: dict[str, str]) -> None:
    (chunk,) = chunk_ids(client, tokens["root"], HIDDEN, "vaulted")
    doc = f"/collections/{HIDDEN}/documents/vaulted"
    assert client.get(doc, headers=h(tokens["agent"])).json()["text"] == BODY  # its own right
    both = {**h(tokens["reader"]), AGENT: tokens["agent"]}
    assert client.get(doc, headers=both).status_code == 404
    assert client.get(f"/chunks/{chunk}", headers=both).status_code == 404
    names = [c["name"] for c in client.get("/me", headers=both).json()["collections"]]
    assert names == [NOTES, PLAIN]
    hits = client.post("/search", json={"lex": ["charm"], "mode": "lex"}, headers=both).json()
    assert {x["collection"] for x in hits["hits"]} == {NOTES, PLAIN}
    r = rpc(client, both, "tools/call", name="get_document", arguments={"doc_id": "vaulted"})
    assert r.json()["result"]["content"][0]["text"].startswith("not_found: ")
    r = rpc(client, both, "resources/read", uri=f"pg-retrieve://{HIDDEN}/vaulted")
    assert r.json()["error"]["message"].startswith("not_found: ")
    # nor any right to write
    r = client.put(f"/collections/{NOTES}/documents/x", json={"text": "x"}, headers=both)
    assert r.status_code == 403


@pytest.mark.db
def test_spans_carry_the_id_of_the_agent_token(
    client: TestClient, tokens: dict[str, str], spans: InMemorySpanExporter
) -> None:
    agent_id = client.get("/me", headers=h(tokens["agent"])).json()["token"]["id"]
    both = {**h(tokens["reader"]), AGENT: tokens["agent"]}
    for call in (lambda: client.get("/me", headers=both), lambda: rpc(client, both, "tools/list")):
        spans.clear()
        assert call().status_code == 200
        attrs = [dict(s.attributes or {}) for s in spans.get_finished_spans()]
        assert [a["pg_retrieve.agent_token.id"] for a in attrs if "http.route" in a] == [agent_id]
        assert tokens["agent"] not in str(attrs)


# inside the service, and switched off --------------------------------------------------------


@pytest.mark.db
def test_rerank_sees_the_full_text(
    client: TestClient, tokens: dict[str, str], judge: Judge, spans: InMemorySpanExporter
) -> None:
    body = {"lex": ["charm"], "mode": "lex", "rerank": True, "collections": [NOTES]}
    spans.clear()
    r = client.post("/search", json=body, headers=h(tokens["reader"]))
    assert r.json()["stages"]["rerank"] == "ok"
    assert len(judge.seen) == 3
    assert all(MARK in passage for passage in judge.seen)
    assert MARK not in str([dict(s.attributes or {}) for s in spans.get_finished_spans()])


@pytest.mark.db
@OFF
def test_switched_off_nothing_changes(client: TestClient, tokens: dict[str, str]) -> None:
    ann = h(tokens["reader"])
    plain = ways_out(client, tokens["root"], ann, NOTES, "closed")
    for name, r in plain.items():
        assert MARK in r.text, name
        assert "text_limited" not in r.text, name
        if not name.startswith("resource"):
            assert "rights" not in body_of(name, r, "closed"), name
    # the header means nothing, valid or not
    for value in (tokens["agent"], tokens["plain_agent"], "nonsense"):
        r = client.get(f"/collections/{NOTES}/documents/closed", headers={**ann, AGENT: value})
        assert r.json() == plain["whole"].json()
        assert rpc(client, {**ann, AGENT: value}, "tools/list").status_code == 200
