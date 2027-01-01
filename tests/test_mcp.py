"""The MCP endpoint and its `search` tool over Streamable HTTP (docs/spec.md 4)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient
from helpers import HOST, Cli, h, token_for
from test_search_legs import COLL, MODEL, corpus, embedders  # noqa: F401 (fixtures)

from pg_retrieve.mcp_server import TOOLS, instructions

VERSION = "2025-06-18"
MODERN = "2026-07-28"  # has `server/discover` in place of `initialize`
HEADERS = {"accept": "application/json, text/event-stream", "mcp-protocol-version": VERSION}
BASE: dict[str, Any] = {
    "models": {"endpoints": {"gw": {"base_url": "http://unused"}}, "embedding": {"bow": MODEL}},
    "index": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@1"},
    "mcp": {
        "instructions": "Collections hold DELPHI notes.",
        "collection_instructions": {
            COLL: "Internal notes.",
            f"{COLL.split('/')[0]}/*": "One experiment.",
            "secret/plans": "Nobody may know.",
        },
    },
}


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    return BASE


def rpc(
    client: TestClient, token: str | None, method: str, params: dict[str, Any] | None = None,
    **headers: str,
) -> Any:  # fmt: skip
    hd = {**HEADERS, **(h(token) if token else {}), **headers}
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return client.post(f"{HOST}/mcp", json=body, headers=hd)


def call(client: TestClient, token: str, **arguments: Any) -> dict[str, Any]:
    r = rpc(client, token, "tools/call", {"name": "search", "arguments": arguments})
    assert r.status_code == 200, r.text
    result: dict[str, Any] = r.json()["result"]
    return result


def test_instructions_follow_the_tools() -> None:
    text = instructions({"search"}, "Extra line.")
    assert "`search`" in text
    assert "`outline`" not in text  # not registered yet
    assert text.endswith("\n\nExtra line.")
    assert "`outline`" in instructions({"search", "outline", "get_document"})


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_initialize_and_list(client: TestClient, root: str) -> None:
    r = rpc(client, root, "initialize", {
        "protocolVersion": VERSION, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    })  # fmt: skip
    assert r.status_code == 200, r.text
    info = r.json()["result"]
    assert info["serverInfo"]["name"] == "pg-retrieve"
    assert "Write separate `lex`" in info["instructions"]
    assert info["instructions"].endswith(
        "Collections hold DELPHI notes.\n\nCollections:\n"
        f"- `{COLL}`: Internal notes.\n- `{COLL.split('/')[0]}/*`: One experiment."
    )
    tools = rpc(client, root, "tools/list").json()["result"]["tools"]
    by_name = {t["name"]: t for t in tools}
    assert set(by_name) == TOOLS
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)
    assert {"query", "lex", "vec", "filters", "fields", "text"} <= set(
        by_name["search"]["inputSchema"]["properties"]
    )
    assert "Call `outline` before reading" in info["instructions"]
    for name in ("search", "list_documents"):  # the syntax, not only the fields (7.5)
        filters = by_name[name]["inputSchema"]["properties"]["filters"]
        assert '{"from": .., "to": ..}' in filters["description"]


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_instructions_name_only_readable_collections(client: TestClient, run_cli: Cli) -> None:
    params = {
        "protocolVersion": VERSION, "capabilities": {}, "clientInfo": {"name": "t", "version": "1"},
    }  # fmt: skip
    eve = token_for(run_cli, "eve")  # no grant on any collection
    text = rpc(client, eve, "initialize", params).json()["result"]["instructions"]
    assert text.endswith("Collections hold DELPHI notes.")
    run_cli("grant", "principal", "eve", COLL, "read")
    text = rpc(client, eve, "initialize", params).json()["result"]["instructions"]
    assert f"- `{COLL}`: Internal notes." in text
    assert "secret" not in text
    meta = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "t", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    modern = {"mcp-protocol-version": MODERN, "mcp-method": "server/discover"}
    r = rpc(client, eve, "server/discover", {"_meta": meta}, **modern)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["instructions"] == text


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_search_tool(client: TestClient, root: str) -> None:
    res = call(client, root, lex=["charm"], vec=["charm quark lifetime"], fields=["year"])
    assert res["isError"] is False
    out = res["structuredContent"]
    assert out["hits"][0]["doc_id"] == "charm"
    assert out["hits"][0]["fields"] == {"year": 1997}
    assert out["legs"] == {"lex": "ok", "vec": "ok"}
    assert json.loads(res["content"][0]["text"]) == out  # the same body, as compact text
    assert ": " not in res["content"][0]["text"][:40]


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_search_tool_errors(client: TestClient, root: str, run_cli: Cli) -> None:
    res = call(client, root, lex=["charm"], filters={"nope": 1})
    assert res["isError"] is True
    assert res["content"][0]["text"].startswith("invalid_filter: ")
    res = call(client, root, lex=["charm"], filters={"year": {"from": 1997}})
    assert [h["doc_id"] for h in res["structuredContent"]["hits"]] == ["charm"]
    res = call(client, root, lex=["charm"], filters={"year": {"from": 1998}})
    assert res["structuredContent"]["hits"] == []
    res = call(client, root, lex=["charm"], collections=["missing"])
    assert res["content"][0]["text"].startswith("not_found: ")
    res = call(client, root, hyde="only a passage")
    assert res["isError"] is True
    assert res["content"][0]["text"].startswith("invalid: ")
    outsider = token_for(run_cli, "eve")
    assert call(client, outsider, lex=["charm"])["structuredContent"]["hits"] == []
    res = call(client, outsider, lex=["charm"], collections=[COLL])  # unreadable: nonexistent
    assert res["content"][0]["text"].startswith("not_found: ")


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_endpoint_needs_a_token(client: TestClient, root: str) -> None:
    r = rpc(client, None, "tools/list")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"
    assert rpc(client, "not-a-token", "tools/list").status_code == 401


CHECKED: dict[str, Any] = {
    **BASE,
    "mcp": {"allowed_hosts": ["testserver"], "allowed_origins": ["https://kb.example.org"]},
}


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
@pytest.mark.parametrize("config_overrides", [CHECKED])
def test_host_and_origin(client: TestClient, root: str) -> None:
    assert rpc(client, root, "tools/list").status_code == 200
    assert rpc(client, root, "tools/list", origin="https://kb.example.org").status_code == 200
    assert rpc(client, root, "tools/list", origin="https://evil.example").status_code == 403
    assert rpc(client, root, "tools/list", host="evil.example").status_code == 421
