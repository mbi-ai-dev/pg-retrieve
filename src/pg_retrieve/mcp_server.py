"""The MCP server over Streamable HTTP (docs/spec.md 4).

A thin layer over the same core as the HTTP API, with the same access checks. The
endpoint is a plain ASGI route in the FastAPI app: a wrapper checks `Host` and `Origin`,
authenticates the bearer token and puts the caller and the service into the request
scope, where the tools find them. The transport is stateless with JSON responses, so no
MCP session lives in a replica (4.2).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from types import SimpleNamespace
from typing import Annotated, Any, Literal

from mcp.server.context import CallNext, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError, ToolError
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp, StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp.types import (
    INVALID_PARAMS,
    CallToolResult,
    ListResourcesResult,
    PaginatedRequestParams,
    Resource,
    TextContent,
    ToolAnnotations,
)
from psycopg import AsyncConnection
from pydantic import Field, StrictFloat, StrictInt, ValidationError
from pydantic_core import to_jsonable_python
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

import pg_retrieve
from pg_retrieve import plain, reading
from pg_retrieve.api.deps import Service, authenticate, bearer, with_agent_token
from pg_retrieve.api.errors import BEARER_INVALID, ApiError
from pg_retrieve.auth import store as auth_store
from pg_retrieve.auth.model import Caller, matches
from pg_retrieve.auth.oidc import IssuerUnavailableError
from pg_retrieve.config import McpConfig
from pg_retrieve.search import pipeline
from pg_retrieve.search.scope import ScopeError

# Server instructions (4.3): each line names the tools it needs, and is left out while
# one of them is not registered.
_INSTRUCTIONS: list[tuple[tuple[str, ...], str]] = [
    (
        ("search",),
        "Start with `search` (or `list_documents`); treat hits and snippets as leads, not facts.",
    ),
    (
        ("outline", "get_document"),
        "Call `outline` before reading a long document; read sections or line ranges "
        "with `get_document`, not whole documents.",
    ),
    (
        ("search",),
        'Write separate `lex` queries (keywords, exact terms, symbols; "phrases" in '
        "double quotes, -term to exclude) and `vec` queries (a natural-language "
        "sentence); use `query` only for a plain question.",
    ),
    (
        ("search",),
        "Cite as [[<doc_id>]] with section, lines or pages, exactly as returned.",
    ),
]

_SEARCH = (
    "Find chunks of documents in the readable collections. Give `lex` and `vec` queries, "
    "or a plain `query`. Each hit has the document id, title, heading path, line and page "
    "range, a snippet and score components; the response gives the index settings used "
    "per collection. Leave `expand`, `expand_hits`, `lex_ranker` and `explain` unset: they "
    "are switches for evaluation."
)

Str = Annotated[str, Field(min_length=1, max_length=1000)]


def instructions(
    tools: set[str],
    extra: str = "",
    by_collection: Mapping[str, str] | None = None,
    readable: Collection[str] = (),
) -> str:
    """The server instructions; of `by_collection` only what matches a `readable` name."""
    lines = [f"- {text}" for needs, text in _INSTRUCTIONS if set(needs) <= tools]
    out = "pg-retrieve: hybrid search over Markdown documents.\n" + "\n".join(lines)
    if extra.strip():
        out += "\n\n" + extra.strip()
    shown = [
        f"- `{pattern}`: {text.strip()}"
        for pattern, text in (by_collection or {}).items()
        if any(matches(pattern, name) for name in readable)
    ]
    return out + ("\n\nCollections:\n" + "\n".join(shown) if shown else "")


class _InstructionsByCaller:
    """Adds the instructions on collections the caller can read (4.3)."""

    def __init__(self, config: McpConfig) -> None:
        self.config = config

    async def __call__(self, ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> Any:
        result = await call_next(ctx)
        if ctx.method not in ("initialize", "server/discover") or not isinstance(result, dict):
            return result
        svc, who = _state_of(ctx.request)
        async with svc.pool.connection() as conn:
            readable = await auth_store.visible_collections(conn, who)
        text = instructions(
            TOOLS, self.config.instructions, self.config.collection_instructions, readable
        )
        return {**result, "instructions": text}


def _state(ctx: Context) -> tuple[Service, Caller]:
    return _state_of(ctx.request_context.request)


def _state_of(request: Any) -> tuple[Service, Caller]:
    state = getattr(request, "scope", {}).get("state", {})
    svc, who = state.get("pg_retrieve.service"), state.get("pg_retrieve.caller")
    if svc is None or who is None:  # never reached through the endpoint wrapper
        raise ToolError("unauthenticated: a valid bearer token is required")
    return svc, who


def _error(error: str, message: str, detail: dict[str, Any] | None = None) -> CallToolResult:
    """A tool error whose text starts with the error code of 11.1 (4.4)."""
    extra = f" {json.dumps(detail, sort_keys=True)}" if detail else ""
    text = f"{error}: {message}{extra}"
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


TOOLS = {"search", "list_collections", "list_documents", "outline", "get_document", "get_chunk"}
"""Registered below; the instructions follow this set."""
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)

DocId = Annotated[str, Field(description="a document id, or an alias scheme:value")]
InCollection = Annotated[
    str | None,
    Field(description="the document's collection; needed only when the id is in several"),
]

Filters = Annotated[
    dict[str, Any] | None,
    Field(
        description="metadata filters by the fields of list_collections, all of which must hold: "
        'a value, a list (any of them), {"from": .., "to": ..} for numbers and dates (inclusive, '
        'either may be left out), {"any": [..]} or {"all": [..]} for list fields. Example: '
        '{"year": {"from": 1997}, "language": ["en", "fr"]}'
    ),
]


class _Server(MCPServer):
    """`resources/list` per caller and paginated, where the SDK lists only registered
    resources; and tool arguments checked for what cannot be stored."""

    page_size = 100

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context | None = None
    ) -> Any:
        if (found := plain.problem(arguments)) is not None:  # as HTTP bodies (11.1)
            return _error("invalid", found)
        return await super().call_tool(name, arguments, context)

    async def _handle_list_resources(
        self, ctx: ServerRequestContext[Any], params: PaginatedRequestParams | None
    ) -> ListResourcesResult:
        svc, who = _state_of(ctx.request)
        cursor = params.cursor if params is not None else None
        try:
            async with svc.pool.connection() as conn:
                rows, nxt = await reading.document_page(conn, who, self.page_size, cursor)
        except ScopeError as exc:
            raise MCPError(code=INVALID_PARAMS, message=f"{exc.error}: {exc.message}") from exc
        return ListResourcesResult(
            resources=[
                Resource(
                    uri=f"{SCHEME}://{r['collection']}/{r['doc_id']}",
                    name=r["doc_id"],
                    title=r["title"],
                    description=r["summary"],
                    mime_type="text/markdown",
                )
                for r in rows
            ],
            next_cursor=nxt,
        )


SCHEME = "pg-retrieve"


def build(config: McpConfig) -> MCPServer:
    server: MCPServer = _Server(
        name="pg-retrieve",
        version=pg_retrieve.__version__,
        instructions=instructions(TOOLS, config.instructions),
        middleware=[_InstructionsByCaller(config)] if config.collection_instructions else None,
    )

    @server.tool(
        description=_SEARCH,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        structured_output=False,  # the result below carries its structured content itself
    )
    async def search(
        ctx: Context,
        query: Annotated[Str | None, Field(description="a plain question")] = None,
        lex: Annotated[
            list[Str] | None, Field(description="lexical queries (at most 4)", max_length=4)
        ] = None,
        vec: Annotated[
            list[Str] | None, Field(description="vector queries (at most 4)", max_length=4)
        ] = None,
        hyde: Annotated[
            str | None, Field(description="a hypothetical passage for the vector leg")
        ] = None,
        collections: Annotated[
            list[str] | None,
            Field(description="collection names or prefixes such as delphi/*; default all"),
        ] = None,
        filters: Filters = None,
        mode: Literal["lex", "vec", "hybrid"] = "hybrid",
        rerank: bool | None = None,
        limit: Annotated[int, Field(ge=1, le=50)] = 10,
        max_per_doc: Annotated[int | None, Field(ge=1)] = None,
        fields: Annotated[
            list[str] | None, Field(description="metadata fields to return with each hit")
        ] = None,
        text: Literal["snippet", "full"] = "snippet",
        expand: bool | None = None,
        expand_hits: bool = False,
        lex_ranker: Literal["ts_rank_cd", "bm25"] | None = None,
        leg_weights: Annotated[
            dict[str, float] | None,
            Field(description="fusion weights of the legs, {lex, vec}, each above 0, at most 10"),
        ] = None,
        protect: Annotated[
            int | None, Field(ge=0, description="keep the top hits of the plain query first")
        ] = None,
        explain: bool = False,
    ) -> CallToolResult:
        svc, who = _state(ctx)
        given = {
            "query": query, "lex": lex or [], "vec": vec or [], "hyde": hyde,
            "collections": collections, "filters": filters, "mode": mode,
            "rerank": rerank, "limit": limit, "max_per_doc": max_per_doc,
            "fields": fields or [], "text": text, "expand": expand,
            "expand_hits": expand_hits, "lex_ranker": lex_ranker, "explain": explain,
            "leg_weights": leg_weights, "protect": protect,
        }  # fmt: skip
        try:
            req = pipeline.SearchRequest.model_validate(given)
        except ValidationError as exc:
            return _error("invalid", "; ".join(e["msg"] for e in exc.errors()))
        pctx = svc.search_context()
        try:
            out = await pipeline.search(pctx, who, req)
        except ScopeError as exc:
            return _error(exc.error, exc.message, exc.detail)
        return _result(out)

    @server.tool(
        description="The readable collections: description, document count, index settings, the "
        "filterable fields with example values, alias schemes, and guidance for agents.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    async def list_collections(
        ctx: Context,
        collections: Annotated[
            list[str] | None, Field(description="names or prefixes such as delphi/*")
        ] = None,
    ) -> CallToolResult:
        async def run(conn: AsyncConnection[Any], svc: Service, who: Caller) -> dict[str, Any]:
            return {"collections": await reading.list_collections(conn, who, collections)}

        return await _call(ctx, run)

    @server.tool(
        description="Browse documents without a query: id, title, a one-line summary when the "
        "collection has one, and listing fields. Filters as in search; sort by doc_id, title "
        "or a declared field (-field for descending); pass `next` back as cursor.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    async def list_documents(
        ctx: Context,
        collections: Annotated[
            list[str] | None, Field(description="names or prefixes such as delphi/*")
        ] = None,
        filters: Filters = None,
        sort: str = "doc_id",
        fields: list[str] | None = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 20,
        cursor: str | None = None,
    ) -> CallToolResult:
        async def run(conn: AsyncConnection[Any], svc: Service, who: Caller) -> dict[str, Any]:
            return await reading.list_documents(
                conn, who, collections=collections, filters=filters, sort=sort,
                fields=fields, limit=limit, cursor=cursor,
            )  # fmt: skip

        return await _call(ctx, run)

    @server.tool(
        description="The entry point for reading a document: metadata, summary, aliases, and "
        "the heading tree with section numbers, line and page ranges, sizes and chunk ids. "
        "Call it before reading a long document.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    async def outline(
        ctx: Context, doc_id: DocId, collection: InCollection = None
    ) -> CallToolResult:
        async def run(conn: AsyncConnection[Any], svc: Service, who: Caller) -> dict[str, Any]:
            return await reading.outline(conn, who, doc_id, collection=collection)

        return await _call(ctx, run)

    @server.tool(
        description="Read a document's text with line numbers, bounded: give at most one of "
        "lines ({from, count} or {from, to}), section (one per call: a number as text, such as "
        '"4.2", or the path to one heading as a list of titles) or pages ({from, to}). A '
        "long read is cut at a line; continue with the returned `next` selector. "
        "Cite the line numbers as shown.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    async def get_document(
        ctx: Context,
        doc_id: DocId,
        collection: InCollection = None,
        lines: dict[str, int] | None = None,
        section: str | list[str] | StrictInt | StrictFloat | None = None,
        pages: dict[str, int] | None = None,
    ) -> CallToolResult:
        async def run(conn: AsyncConnection[Any], svc: Service, who: Caller) -> dict[str, Any]:
            sel = reading.selector({"lines": lines, "section": section, "pages": pages})
            return await reading.read(
                conn, who, doc_id, collection=collection, sel=sel,
                max_chars=svc.config.mcp.max_chars, numbered=True,
                restricted=svc.config.access.restricted_text,
            )  # fmt: skip

        return await _call(ctx, run, text_apart=True)

    @server.tool(
        description="One chunk by id, with its text, provenance and the ids of the previous "
        "and next chunk, to read around a search hit.",
        annotations=READ_ONLY,
        structured_output=False,
    )
    async def get_chunk(
        ctx: Context,
        chunk_id: str,
        fields: list[str] | None = None,
        text: Literal["full", "snippet"] = "full",
    ) -> CallToolResult:
        async def run(conn: AsyncConnection[Any], svc: Service, who: Caller) -> dict[str, Any]:
            return await reading.get_chunk(
                conn, who, chunk_id, fields=fields or [], text=text,
                snippet_chars=svc.config.search.snippet_chars,
                restricted=svc.config.access.restricted_text,
            )  # fmt: skip

        return await _call(ctx, run)

    @server.resource(
        SCHEME + "://{+path}{?lines,section,pages}",
        name="document",
        title="A document of a readable collection",
        description="pg-retrieve://<collection>/<doc_id or alias>, optionally with "
        "?lines=220-299, ?section=4.2 or ?pages=12-13; reads are capped and say how to "
        "continue in a closing comment line.",
        mime_type="text/markdown",
    )
    async def document(
        path: str, ctx: Context, lines: str = "", section: str = "", pages: str = ""
    ) -> str:
        svc, who = _state(ctx)
        try:
            async with svc.pool.connection() as conn:
                collection, ref = await reading.split_path(conn, who, path)
                raw: dict[str, Any] = {}
                if lines:
                    raw["lines"] = reading.parse_range(lines, "lines")
                if section:
                    raw["section"] = section
                if pages:
                    raw["pages"] = reading.parse_range(pages, "pages")
                out = await reading.read(
                    conn, who, ref, collection=collection, sel=reading.selector(raw),
                    max_chars=svc.config.mcp.max_chars,
                    restricted=svc.config.access.restricted_text,
                )  # fmt: skip
        except ScopeError as exc:
            text = f"{exc.error}: {exc.message}"
            if exc.status == 404:
                raise ResourceNotFoundError(text) from exc
            raise ResourceError(text) from exc
        if out["text"] is None:
            return _limited_note(out)
        text = str(out["text"])
        if out["next"] is not None:
            a, b = out["lines"]
            nxt = out["next"]["lines"]
            text += (
                f"\n<!-- pg-retrieve: lines {a}-{b} of {out['total_lines']}; "
                f"continue with ?lines={nxt['from']}-{nxt['to']} -->"
            )
        return text

    return server


def _limited_note(out: dict[str, Any]) -> str:
    """What a resource says instead of a restricted document's text (1.13)."""
    rights = "unknown" if out["rights"] is None else out["rights"]
    lines = [
        f"The text of `{out['doc_id']}` ({out['title']}) is restricted and not returned here.",
        "",
        f"- Collection: {out['collection']}",
        f"- Rights: {rights}",
    ]
    if out["source"]:
        source = json.dumps(to_jsonable_python(out["source"]), ensure_ascii=False)
        lines.append(f"- Source: {source}")
    return "\n".join(lines) + "\n"


Body = Callable[[AsyncConnection[Any], Service, Caller], Awaitable[dict[str, Any]]]


async def _call(ctx: Context, run: Body, *, text_apart: bool = False) -> CallToolResult:
    """One tool call: the caller, a connection, and errors as tool errors (4.4)."""
    svc, who = _state(ctx)
    try:
        async with svc.pool.connection() as conn:
            out = await run(conn, svc, who)
    except ScopeError as exc:
        return _error(exc.error, exc.message, exc.detail)
    return _result(out, text_apart=text_apart)


def _result(out: dict[str, Any], *, text_apart: bool = False) -> CallToolResult:
    """The body as structured content, and once as compact JSON text for older clients.

    Values are serialised as FastAPI does for the HTTP twin (datetimes in ISO form). With
    `text_apart`, the document text follows the JSON as its own block, unescaped.
    """
    body: dict[str, Any] = to_jsonable_python(out)
    text_apart = text_apart and body.get("text") is not None  # null: limited (1.13)
    head = {k: v for k, v in body.items() if k != "text"} if text_apart else body
    blocks = [
        TextContent(type="text", text=json.dumps(head, ensure_ascii=False, separators=(",", ":")))
    ]
    if text_apart:
        blocks.append(TextContent(type="text", text=str(body["text"])))
    return CallToolResult(content=blocks, structured_content=body)


class Endpoint:
    """The ASGI endpoint at `mcp.path`: host and origin checks, then the bearer token."""

    def __init__(self, server: MCPServer, config: McpConfig) -> None:
        self.config = config
        # makes the session manager; Host and Origin are checked here instead (4.2)
        off = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        server.streamable_http_app(json_response=True, stateless_http=True, transport_security=off)
        self.manager: StreamableHTTPSessionManager = server.session_manager
        self.app = StreamableHTTPASGIApp(self.manager)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope["route"] = SimpleNamespace(path=self.config.path)  # for the access log and spans
        headers = Headers(scope=scope)
        host, origin = headers.get("host"), headers.get("origin")
        if self.config.allowed_hosts and host not in self.config.allowed_hosts:
            return await _plain(send, 421, "invalid Host header")
        if self.config.allowed_origins and origin and origin not in self.config.allowed_origins:
            return await _plain(send, 403, "invalid Origin header")
        svc: Service = scope["app"].state.service
        token = bearer(headers)
        try:
            who = await authenticate(svc, token)
            if who is not None:
                who = await with_agent_token(svc, who, headers)
        except IssuerUnavailableError as exc:
            body = {"error": "issuer_unavailable", "message": str(exc),
                    "detail": {"issuer": exc.issuer}}  # fmt: skip
            return await _json(send, 503, body, [(b"retry-after", b"60")])
        except ApiError as exc:  # the agent token (1.13)
            body = {"error": exc.error, "message": exc.message, "detail": exc.detail}
            extra = [(k.lower().encode(), v.encode()) for k, v in (exc.headers or {}).items()]
            return await _json(send, exc.status, body, extra)
        if who is None:
            body = {"error": "unauthenticated", "message": "a valid bearer token is required",
                    "detail": {}}  # fmt: skip
            challenge = (BEARER_INVALID if token else "Bearer").encode()
            return await _json(send, 401, body, [(b"www-authenticate", challenge)])
        scope.setdefault("state", {})
        scope["state"]["pg_retrieve.service"] = svc
        scope["state"]["pg_retrieve.caller"] = who
        await self.app(scope, receive, send)


async def _json(
    send: Send, status: int, body: dict[str, Any], extra: Sequence[tuple[bytes, bytes]] = ()
) -> None:
    data = json.dumps(body).encode()
    headers = [(b"content-type", b"application/json"), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": data})


async def _plain(send: Send, status: int, text: str) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"text/plain")]})  # fmt: skip
    await send({"type": "http.response.body", "body": text.encode()})
