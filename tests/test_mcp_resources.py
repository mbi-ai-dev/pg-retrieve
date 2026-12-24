"""MCP resources and the stdio proxy (docs/spec.md 4.2, 4.5, 4.9)."""

from __future__ import annotations

from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from helpers import HOST, Cli, h, token_for
from mcp import Client
from test_reading import COLL, LINES, OTHER, TEXT, corpus, line_of, put  # noqa: F401 (fixture)

from pg_retrieve import cli, mcp_stdio

MCP = {"accept": "application/json, text/event-stream", "mcp-protocol-version": "2025-06-18"}


def rpc(client: TestClient, token: str, method: str, **params: Any) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    r = client.post(f"{HOST}/mcp", json=body, headers={**MCP, **h(token)})
    assert r.status_code == 200, r.text
    return r.json()


def read(client: TestClient, token: str, uri: str) -> Any:
    return rpc(client, token, "resources/read", uri=uri)


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_resource_reads(client: TestClient, root: str) -> None:
    templates = rpc(client, root, "resources/templates/list")["result"]["resourceTemplates"]
    assert [t["uriTemplate"] for t in templates] == ["pg-retrieve://{+path}{?lines,section,pages}"]
    out = read(client, root, f"pg-retrieve://{COLL}/b-life")["result"]["contents"][0]
    assert (out["mimeType"], out["text"]) == ("text/markdown", TEXT.rstrip("\n"))
    part = read(client, root, f"pg-retrieve://{COLL}/b-life?section=2")["result"]["contents"]
    assert part[0]["text"].startswith("# 2 Results")
    first = line_of("# 1 Introduction")
    lines = read(client, root, f"pg-retrieve://{COLL}/b-life?lines={first}-{first + 1}")
    assert lines["result"]["contents"][0]["text"] == "\n".join(LINES[first - 1 : first + 1])
    pages = read(client, root, f"pg-retrieve://{COLL}/b-life?pages=2-2")["result"]["contents"]
    assert pages[0]["text"].startswith("# 2 Results")
    by_alias = read(client, root, f"pg-retrieve://{COLL}/doi:10.1000/abc/7")
    assert by_alias["result"]["contents"][0]["text"] == TEXT.rstrip("\n")
    in_other = read(client, root, f"pg-retrieve://{OTHER}/charm")["result"]["contents"]
    assert in_other[0]["text"].startswith("# Charm thesis")


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_resource_errors_and_truncation(client: TestClient, root: str, run_cli: Cli) -> None:
    missing = read(client, root, f"pg-retrieve://{COLL}/nope")
    assert missing["error"]["code"] == -32602
    assert missing["error"]["message"].startswith("not_found: ")
    outsider = token_for(run_cli, "eve")
    hidden = read(client, outsider, f"pg-retrieve://{COLL}/b-life")
    assert hidden["error"]["code"] == -32602  # unreadable is missing
    bad = read(client, root, f"pg-retrieve://{COLL}/b-life?section=9")
    assert bad["error"]["message"].startswith("no_section: ")
    long = "\n".join(f"line {i} " + "x" * 100 for i in range(300)) + "\n"
    put(client, root, COLL, "long", long)
    text = read(client, root, f"pg-retrieve://{COLL}/long")["result"]["contents"][0]["text"]
    *body, note = text.split("\n")
    assert len("\n".join(body)) <= 12000
    assert note == f"<!-- pg-retrieve: lines 1-{len(body)} of 300; continue with " \
        f"?lines={len(body) + 1}-300 -->"  # fmt: skip


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_resource_listing(client: TestClient, root: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from pg_retrieve.mcp_server import _Server

    monkeypatch.setattr(_Server, "page_size", 2)
    first = rpc(client, root, "resources/list")["result"]
    assert [r["uri"] for r in first["resources"]] == [
        f"pg-retrieve://{COLL}/b-life", f"pg-retrieve://{COLL}/charm",
    ]  # fmt: skip
    assert first["resources"][0]["title"] == "B lifetime study"
    assert first["resources"][0]["description"].startswith("Measures the b lifetime")
    assert first["resources"][0]["mimeType"] == "text/markdown"
    rest = rpc(client, root, "resources/list", cursor=first["nextCursor"])["result"]
    assert [r["uri"] for r in rest["resources"]] == [f"pg-retrieve://{OTHER}/charm"]
    assert "nextCursor" not in rest or rest["nextCursor"] is None


# the stdio proxy ---------------------------------------------------------------------------


def test_settings() -> None:
    assert mcp_stdio.settings(None, {"PG_RETRIEVE_URL": "https://x/", "PG_RETRIEVE_TOKEN": "t"}) \
        == ("https://x", "t")  # fmt: skip
    assert mcp_stdio.settings("https://y", {"PG_RETRIEVE_TOKEN": "t"}) == ("https://y", "t")
    # the prefix belongs to the HTTP API; --path is the full path of the MCP endpoint
    got = mcp_stdio.settings("https://y:8443/api/", {"PG_RETRIEVE_TOKEN": "t"})
    assert got == ("https://y:8443", "t")
    with pytest.raises(mcp_stdio.StdioError, match="not a service URL"):
        mcp_stdio.settings("search.example.org", {"PG_RETRIEVE_TOKEN": "t"})
    with pytest.raises(mcp_stdio.StdioError, match="PG_RETRIEVE_TOKEN"):
        mcp_stdio.settings("https://y", {})
    with pytest.raises(mcp_stdio.StdioError, match="PG_RETRIEVE_URL"):
        mcp_stdio.settings(None, {"PG_RETRIEVE_TOKEN": "t"})


def test_cli_needs_the_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("PG_RETRIEVE_URL", raising=False)
    monkeypatch.delenv("PG_RETRIEVE_TOKEN", raising=False)
    assert cli.main(["mcp"]) == 2
    out = capsys.readouterr()
    assert out.out == ""  # stdout belongs to the protocol
    assert "PG_RETRIEVE_URL" in out.err


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_stdio_proxy_forwards_to_the_service(client: TestClient, root: str) -> None:
    async def run() -> dict[str, Any]:
        transport = httpx2.ASGITransport(app=client.app)
        async with (
            httpx2.AsyncClient(transport=transport, base_url="http://testserver") as http,
            mcp_stdio.remote("http://testserver/mcp", root, http) as service,
            Client(mcp_stdio.proxy(service)) as local,
        ):
            tools = await local.list_tools()
            doc = await local.call_tool("get_document", {"doc_id": "b-life",
                                                         "section": "2"})  # fmt: skip
            bad = await local.call_tool("outline", {"doc_id": "charm"})
            listed = await local.list_resources()
            res = await local.read_resource(f"pg-retrieve://{COLL}/b-life?section=2")
            return {
                "instructions": local.instructions,
                "tools": sorted(t.name for t in tools.tools),
                "doc": doc.structured_content,
                "bad": (doc.is_error, bad.is_error, bad.content[0].text),  # type: ignore[union-attr]
                "uris": [str(r.uri) for r in listed.resources],
                "res": res.contents[0].text,  # type: ignore[union-attr]
            }

    assert client.portal is not None
    got = client.portal.call(run)
    assert "Call `outline` before reading" in got["instructions"]
    assert got["tools"] == ["get_chunk", "get_document", "list_collections", "list_documents",
                            "outline", "search"]  # fmt: skip
    assert got["doc"]["heading_path"] == ["2 Results"]
    assert got["bad"][:2] == (False, True)
    assert got["bad"][2].startswith("ambiguous: ")
    assert f"pg-retrieve://{COLL}/b-life" in got["uris"]
    assert got["res"].startswith("# 2 Results")


TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
PARENT = f"00-{TRACE}-00f067aa0ba902b7-01"


def test_trace_headers(capsys: pytest.CaptureFixture[str]) -> None:
    assert mcp_stdio.trace_headers({}) == {}
    assert mcp_stdio.trace_headers({"TRACEPARENT": PARENT.upper(), "TRACESTATE": "a=1"}) == {
        "traceparent": PARENT,
        "tracestate": "a=1",
    }
    for bad in ("x", f"00-{'0' * 32}-00f067aa0ba902b7-01", f"ff-{TRACE}-00f067aa0ba902b7-01"):
        assert mcp_stdio.trace_headers({"TRACEPARENT": bad, "TRACESTATE": "a=1"}) == {}
        assert "not a valid traceparent" in capsys.readouterr().err


@pytest.mark.db
@pytest.mark.usefixtures("corpus")
def test_stdio_proxy_continues_the_trace(client: TestClient, root: str) -> None:
    seen: list[str] = []

    async def record(response: httpx2.Response) -> None:
        seen.append(response.headers.get("x-trace-id", ""))

    async def run() -> None:
        transport = httpx2.ASGITransport(app=client.app)
        trace = mcp_stdio.trace_headers({"TRACEPARENT": PARENT})
        async with (
            httpx2.AsyncClient(
                transport=transport,
                base_url="http://testserver",
                event_hooks={"response": [record]},
            ) as http,
            mcp_stdio.remote("http://testserver/mcp", root, http, trace) as service,
            Client(mcp_stdio.proxy(service)) as local,
        ):
            await local.call_tool("outline", {"doc_id": "b-life"})

    assert client.portal is not None
    client.portal.call(run)
    assert seen
    assert set(seen) == {TRACE}
