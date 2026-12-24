"""`pg-retrieve mcp`: the MCP server on stdio, as a proxy of the service (docs/spec.md 4.2, 4.9).

It never opens the database. It connects to the service's MCP endpoint with the bearer
token, takes over the server's instructions and forwards the tool and resource requests
unchanged, so it always offers exactly what the service offers. Nothing but MCP messages
goes to stdout.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx2
from mcp import Client, types
from mcp.client.streamable_http import streamable_http_client
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel.server import Server
from mcp.server.stdio import stdio_server

import pg_retrieve

TIMEOUT_S = 60.0  # a search with expansion and rerank stays well inside
_TRACEPARENT = re.compile(r"^[0-9a-f]{2}-(?!0{32})[0-9a-f]{32}-(?!0{16})[0-9a-f]{16}-[0-9a-f]{2}$")


class StdioError(Exception):
    """A setting the proxy cannot start without."""


def settings(url: str | None, environ: dict[str, str] | os._Environ[str]) -> tuple[str, str]:
    """The scheme and host of the service URL (argument, else PG_RETRIEVE_URL) and the token
    (PG_RETRIEVE_TOKEN only). The MCP path is a full one, so the URL's own path, the prefix
    of the HTTP API, is not part of it (11.1)."""
    base = url or environ.get("PG_RETRIEVE_URL", "")
    token = environ.get("PG_RETRIEVE_TOKEN", "")
    if not base:
        raise StdioError("set PG_RETRIEVE_URL or --url to the service URL")
    if not token:
        raise StdioError("set PG_RETRIEVE_TOKEN to a pg-retrieve token")
    parts = urlsplit(base)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise StdioError(f"not a service URL: {base}")
    return f"{parts.scheme}://{parts.netloc}", token


def trace_headers(environ: dict[str, str] | os._Environ[str]) -> dict[str, str]:
    """W3C trace context from the environment carrier (15.2); empty without a valid one."""
    parent = environ.get("TRACEPARENT", "").strip().lower()
    if not parent:
        return {}
    if not _TRACEPARENT.match(parent) or parent.startswith("ff"):
        print("pg-retrieve mcp: TRACEPARENT is not a valid traceparent; ignored", file=sys.stderr)
        return {}
    out = {"traceparent": parent}
    state = environ.get("TRACESTATE", "").strip()
    if state:
        out["tracestate"] = state
    return out


@asynccontextmanager
async def remote(
    url: str,
    token: str,
    http: httpx2.AsyncClient | None = None,
    trace: dict[str, str] | None = None,
) -> AsyncIterator[Client]:
    """A client session with the service's MCP endpoint, authenticated by the token, and
    with the trace context to continue, if any."""
    own = http is None
    client = http or httpx2.AsyncClient(timeout=TIMEOUT_S)
    client.headers["authorization"] = f"Bearer {token}"
    client.headers.update(trace or {})
    try:
        async with Client(streamable_http_client(url, http_client=client)) as session:
            yield session
    finally:
        if own:
            await client.aclose()


def proxy(service: Client) -> Server[Any]:
    """A stdio-side server whose every answer comes from the service."""
    s = service.session

    async def list_tools(
        _: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return await s.list_tools(params=params)

    async def call_tool(
        _: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        result = await s.call_tool(params.name, params.arguments or {})
        if not isinstance(result, types.CallToolResult):  # the core never asks for input
            raise RuntimeError(f"unexpected result for {params.name}")
        return result

    async def list_resources(
        _: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return await s.list_resources(params=params)

    async def list_templates(
        _: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListResourceTemplatesResult:
        return await s.list_resource_templates(params=params)

    async def read_resource(
        _: ServerRequestContext[Any], params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        return await s.read_resource(str(params.uri))

    return Server(
        "pg-retrieve",
        version=pg_retrieve.__version__,
        instructions=service.instructions,
        on_list_tools=list_tools,
        on_call_tool=call_tool,
        on_list_resources=list_resources,
        on_list_resource_templates=list_templates,
        on_read_resource=read_resource,
    )


async def serve(url: str, token: str, trace: dict[str, str] | None = None) -> None:
    async with remote(url, token, trace=trace) as service, stdio_server() as (read, write):
        server = proxy(service)
        await server.run(read, write, server.create_initialization_options())


def main(url: str | None, path: str) -> int:
    try:
        base, token = settings(url, os.environ)
    except StdioError as exc:
        print(f"pg-retrieve mcp: {exc}", file=sys.stderr)
        return 2
    try:
        anyio.run(serve, base + path, token, trace_headers(os.environ))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:  # reported on stderr; stdout belongs to the protocol
        leaf = _leaf(exc)
        print(f"pg-retrieve mcp: {base + path}: {type(leaf).__name__}: {leaf}", file=sys.stderr)
        return 1
    return 0


def _leaf(exc: BaseException) -> BaseException:
    """The first underlying error of nested task-group errors."""
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return exc
