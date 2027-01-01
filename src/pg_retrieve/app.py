"""The HTTP service: application factory, lifecycle and the service endpoints.

`/health`, `/ready` (14.7) and `/info` (11.6); the API under `<path_prefix>/v1` (11.1),
with identity, collections and grants from `pg_retrieve.api.routes`. `/info` needs
a caller; its index settings per readable collection are still missing.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

import httpx
import psycopg
from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.propagate import extract
from opentelemetry.trace import SpanKind, Status, StatusCode
from psycopg import sql
from psycopg_pool import AsyncConnectionPool, PoolTimeout
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

import pg_retrieve
from pg_retrieve import chat, embedding, mcp_server, registry
from pg_retrieve.api import documents, errors, indexes
from pg_retrieve.api import reading as reading_api
from pg_retrieve.api import registry as registry_api
from pg_retrieve.api import search as search_api
from pg_retrieve.api.deps import CallerDep, ConnDep, Service, ServiceDep, storable_parameters
from pg_retrieve.api.routes import router
from pg_retrieve.auth import lookups
from pg_retrieve.auth.model import Caller
from pg_retrieve.auth.oidc import Verifier
from pg_retrieve.auth.store import StaticSource, visible_collections
from pg_retrieve.chat import Chat
from pg_retrieve.config import Config
from pg_retrieve.db import migrations
from pg_retrieve.embedding import Embedder
from pg_retrieve.embedding.openai import Endpoint
from pg_retrieve.indexes import queue, stats
from pg_retrieve.indexes import store as index_store
from pg_retrieve.search.expansion import Expander
from pg_retrieve.search.legs import QueryVectors
from pg_retrieve.search.rerank import Reranker
from pg_retrieve.telemetry import Telemetry, setup_logging, setup_telemetry

log = logging.getLogger("pg_retrieve.app")
access_log = logging.getLogger("pg_retrieve.access")

API_VERSION = "v1"
"""The major version of the HTTP API, in every path but the probes' and MCP's (11.1)."""
READY_TIMEOUT_S = 2.0
TRACE_HEADER = b"x-trace-id"


IMPLEMENTED_PROVIDERS = {"token", "oidc"}


def create_app(
    config: Config,
    *,
    conninfo: str = "",
    telemetry: Telemetry | None = None,
    embedders: dict[str, Embedder] | None = None,
    chats: dict[str, Chat] | None = None,
    oidc_transport: httpx.AsyncBaseTransport | None = None,
    ldap_connect: Mapping[str, lookups.Connect] | None = None,
) -> FastAPI:
    """Build the application. `conninfo` empty means the libpq variables (14.2).

    `embedders` and `chats` replace the models built from the configuration, and
    `oidc_transport` carries the OIDC discovery, JWKS and Authentik requests, and
    `ldap_connect` replaces LDAP connections per source key (tests).
    """
    tel = telemetry or setup_telemetry(config)
    missing = [p for p in config.auth.providers if p not in IMPLEMENTED_PROVIDERS]
    if missing:
        raise RuntimeError(f"auth providers not implemented yet: {', '.join(missing)}")
    static = StaticSource.from_config(config.auth)
    endpoints: dict[str, Endpoint] = {}  # the clients built here, shared by the models
    models = embedders if embedders is not None else embedding.build(config, None, endpoints)
    chat_models = chats if chats is not None else chat.build(config, None, endpoints)
    for ep in endpoints.values():  # model spans and content capture (15.3, 15.5)
        ep.tracer = tel.tracer
        ep.capture = tel.capture_content
    mcp_endpoint = mcp_server.Endpoint(mcp_server.build(config.mcp), config.mcp)
    oidc = "oidc" in config.auth.providers and config.auth.issuers
    # built now so that a missing bonsai or secret fails at once; the pool comes later
    group_lookups = lookups.build(
        config.auth, None, transport=oidc_transport, ldap_connect=ldap_connect
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        setup_logging(config, tel)
        await asyncio.to_thread(_prepare_schema, config, conninfo)
        pool = AsyncConnectionPool(
            conninfo,
            min_size=config.database.pool_min,
            max_size=config.database.pool_max,
            kwargs={"options": _session_options(config)},
            open=False,
        )
        await pool.open(wait=False)
        async with pool.connection() as conn:
            added = await registry.register_builtins(conn)
        if added:
            log.info("built-ins registered", extra={"registered": added})
        await _check_indexes(pool, config)
        vectors = QueryVectors(config.search.cache.query_embeddings)
        caches = config.search.cache
        app.state.service = Service(
            config,
            tel,
            pool,
            static,
            models,
            vectors,
            chat_models,
            Expander(caches.expansions),
            Reranker(caches.rerank_scores),
            Verifier(config.auth, oidc_transport) if oidc else None,
            group_lookups,
        )
        group_lookups.pool = pool
        verifier = app.state.service.verifier
        stop = asyncio.Event()
        paces = queue.Paces(config)
        workers = [
            asyncio.create_task(queue.run(pool, config, models, stop, paces))
            for _ in range(config.ingest.embed_concurrency)
        ]
        if config.lexical.bm25.check_interval_s:
            workers.append(asyncio.create_task(stats.run(pool, config, stop)))
        checks = asyncio.create_task(_check_models(models))
        issuers = asyncio.create_task(verifier.load_all()) if verifier else None
        log.info("started", extra={"version": pg_retrieve.__version__})
        try:
            async with mcp_endpoint.manager.run():
                yield
        finally:
            stop.set()
            checks.cancel()
            extra = [issuers] if issuers else []
            for t in extra:
                t.cancel()
            await asyncio.gather(checks, *extra, *workers, return_exceptions=True)
            if verifier:
                await verifier.close()
            await group_lookups.close()
            await embedding.close_endpoints(endpoints)
            await pool.close()
            if telemetry is None:
                tel.shutdown()

    base = f"{config.server.path_prefix}/{API_VERSION}"
    app = FastAPI(
        title="pg-retrieve",
        version=pg_retrieve.__version__,
        lifespan=lifespan,
        openapi_url=f"{base}/openapi.json",
        docs_url=None,
        redoc_url=None,
    )
    app.add_middleware(TraceMiddleware, tracer=tel.tracer)
    errors.install(app)
    api = APIRouter(prefix=base, dependencies=[Depends(storable_parameters)])
    api.include_router(indexes.early)  # .../index/documents
    api.include_router(documents.router)  # before the routes ending in {name:path}
    api.include_router(indexes.router)
    api.include_router(registry_api.router)
    api.include_router(search_api.router)
    api.include_router(reading_api.router)
    api.include_router(router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    async def ready(svc: ServiceDep) -> JSONResponse:
        checks = await _ready_checks(svc)
        ok = all(v == "ok" for v in checks.values())
        body = {"status": "ok" if ok else "unavailable", **checks, **_models_state(svc)}
        if svc.verifier is not None:  # like models, issuers never make it unready (1.12)
            body["issuers"] = svc.verifier.status()
        if svc.lookups is not None and svc.lookups.by_issuer:
            body["group_sources"] = svc.lookups.status()
        return JSONResponse(body, 200 if ok else 503)  # models never make it unready (14.7)

    @api.get("/info")
    async def info(svc: ServiceDep, who: CallerDep, conn: ConnDep) -> dict[str, Any]:
        return {
            **_info(svc.config),
            "embedders": _embedder_status(svc),
            "collections": await _collections(conn, who),
        }

    app.router.routes.append(Route(config.mcp.path, endpoint=mcp_endpoint))
    app.include_router(api)

    return app


# schema and sessions -------------------------------------------------------------------


def _session_options(config: Config) -> str:
    # The schema name is validated by the configuration (lowercase identifier).
    schema = config.database.schema_
    timeout = config.database.statement_timeout_ms
    return f"-c search_path={schema},public -c statement_timeout={timeout}"


def _prepare_schema(config: Config, conninfo: str) -> None:
    """Apply or check migrations at start-up, as database.migrate says (9.4)."""
    schema = config.database.schema_
    with psycopg.connect(conninfo, autocommit=True) as conn:
        if config.database.migrate == "auto":
            for m in migrations.migrate(conn, schema):
                log.info("migration applied", extra={"migration": m.version})
            return
        state = migrations.status(conn, schema)
        if not state.current:
            pending = [m.version for m in state.pending]
            raise RuntimeError(
                f"pending migrations {pending}; run `pg-retrieve migrate` "
                "(database.migrate is check)"
            )


async def _ready_checks(svc: Service) -> dict[str, str]:
    schema = svc.config.database.schema_
    try:
        async with svc.pool.connection(timeout=READY_TIMEOUT_S) as conn:
            cur = await conn.execute(
                sql.SQL("SELECT version, checksum FROM {}.schema_migrations").format(
                    sql.Identifier(schema)
                )
            )
            recorded = {int(v): str(c) for v, c in await cur.fetchall()}
    except (PoolTimeout, psycopg.Error) as exc:
        log.warning("database not ready", extra={"error": type(exc).__name__})
        return {"database": "unavailable", "migrations": "unknown"}
    try:
        current = migrations.compare(recorded, migrations.shipped()).current
    except migrations.MigrationError:
        current = False
    return {"database": "ok", "migrations": "ok" if current else "behind"}


async def _check_indexes(pool: AsyncConnectionPool, config: Config) -> None:
    """Warn of service settings no index can be made with, and of indexes made with others
    (3.3). Neither stops the service: a lexicon is uploaded through it, and an outdated
    index is rebuilt through it."""
    async with pool.connection() as conn:
        try:
            await index_store.check_settings(conn, config)
        except index_store.IndexingError as exc:
            log.warning("index settings cannot be used", extra={"problems": exc.detail["problems"]})
        found = await index_store.all_outdated(conn, config)
    if found:
        log.warning("outdated indexes: rebuild them", extra={"collections": found})


async def _check_models(models: Mapping[str, Embedder]) -> None:
    """The start-up checks of 14.3, in the background; failures only degrade."""
    for name, e in models.items():
        check = getattr(e, "check", None)
        if check is None:
            continue
        await check()
        status = getattr(e, "status", "ok")
        if status != "ok":
            log.warning("embedding model degraded", extra={"model": name, "status": status})


def _embedder_status(svc: Service) -> dict[str, Any]:
    return {
        name: {
            "fingerprint": e.fingerprint,
            "dimension": e.dimension,
            "available": e.available,
            "status": getattr(e, "status", "ok"),
        }
        for name, e in svc.embedders.items()
    }


def _models_state(svc: Service) -> dict[str, Any]:
    """`models`: `ok`, or `degraded` with the reasons per model (14.7)."""
    bad = {
        n: s["status"]
        for n, s in _embedder_status(svc).items()
        if s["status"] not in ("ok", "unchecked")
    }
    return {"models": "degraded", "models_detail": bad} if bad else {"models": "ok"}


def _info(config: Config) -> dict[str, Any]:
    sections = config.results_sections()
    emb = config.index.embedding
    model = config.models.embedding.get(emb) if emb else None
    search = config.search
    return {
        "service": "pg-retrieve",
        "version": pg_retrieve.__version__,
        "config_hash": config.config_hash,
        "packages": [{"name": name} for name in config.extensions.enabled],
        "models": {
            "embedding": None
            if model is None
            else {
                "name": emb,
                "backend": model.backend,
                "model": model.model,
                "fingerprint": model.fingerprint,
                "dimension": model.dimension,
            },
            "expand": search.expand.model if search.expand.enabled else None,
            "rerank": search.rerank.model if search.rerank.enabled else None,
        },
        "lexical_backend": config.index.lexical_backend,
        "telemetry": {"capture_content": config.telemetry.capture_content},
        "config": sections,
    }


async def _collections(conn: psycopg.AsyncConnection[Any], who: Caller) -> dict[str, Any]:
    """What the caller's collections really use, whatever the configuration says now (11.6)."""
    visible = [coll for coll, _ in (await visible_collections(conn, who)).values()]
    found = await index_store.of_collections(conn, [c.id for c in visible])
    return {
        c.name: {"profile": c.profile, "index": found[c.id].out()} for c in visible if c.id in found
    }


# trace context and access log (15.2, 15.4) ---------------------------------------------


class TraceMiddleware:
    """Continue or start a trace per request, return its id, and log one access line.

    Records the route template, method, status and duration; no bodies and no query
    strings, which may hold content (15.1).
    """

    def __init__(self, app: ASGIApp, tracer: trace.Tracer) -> None:
        self.app = app
        self.tracer = tracer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
        parent = extract(headers)
        method = scope["method"]
        start = time.perf_counter()
        status = 500
        token = otel_context.attach(parent)
        try:
            with self.tracer.start_as_current_span(
                f"{method}",
                kind=SpanKind.SERVER,
                attributes={"http.request.method": method},
            ) as span:
                trace_id = format(span.get_span_context().trace_id, "032x").encode()

                async def send_with_id(message: Message) -> None:
                    nonlocal status
                    if message["type"] == "http.response.start":
                        status = message["status"]
                        message.setdefault("headers", [])
                        message["headers"] = [*message["headers"], (TRACE_HEADER, trace_id)]
                    await send(message)

                try:
                    await self.app(scope, receive, send_with_id)
                finally:
                    route = scope.get("route")
                    template = getattr(route, "path", None) or "unmatched"
                    span.update_name(f"{method} {template}")
                    span.set_attribute("http.route", template)
                    span.set_attribute("http.response.status_code", status)
                    if status >= 500:
                        span.set_status(Status(StatusCode.ERROR))
                    access_log.info(
                        "request",
                        extra={
                            "method": method,
                            "route": template,
                            "status": status,
                            "duration_ms": round((time.perf_counter() - start) * 1000, 1),
                        },
                    )
        finally:
            otel_context.detach(token)
