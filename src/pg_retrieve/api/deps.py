"""Request dependencies: the service, a database connection and the caller (1.5)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field, replace
from typing import Annotated, Any

from fastapi import Depends, Request
from opentelemetry import trace
from psycopg import AsyncConnection
from psycopg_pool import AsyncConnectionPool

from pg_retrieve.api.errors import ApiError, invalid_agent_token, unauthenticated
from pg_retrieve.auth import store
from pg_retrieve.auth.lookups import Lookups
from pg_retrieve.auth.model import Caller
from pg_retrieve.auth.oidc import (
    InvalidTokenError,
    IssuerUnavailableError,
    Verifier,
    looks_like_jwt,
)
from pg_retrieve.chat import Chat
from pg_retrieve.config import Config
from pg_retrieve.embedding import Embedder
from pg_retrieve.search import pipeline
from pg_retrieve.search.expansion import Expander
from pg_retrieve.search.legs import QueryVectors
from pg_retrieve.search.rerank import Reranker
from pg_retrieve.telemetry import Telemetry

log = logging.getLogger("pg_retrieve.auth")

AGENT_HEADER = "x-pgr-agent-token"


@dataclass
class Service:
    """What a request needs, built once per process."""

    config: Config
    telemetry: Telemetry
    pool: AsyncConnectionPool
    static_groups: store.StaticSource | None
    embedders: Mapping[str, Embedder] = field(default_factory=dict)
    query_vectors: QueryVectors = field(default_factory=lambda: QueryVectors(0))
    chats: Mapping[str, Chat] = field(default_factory=dict)
    expander: Expander = field(default_factory=lambda: Expander(0))
    reranker: Reranker = field(default_factory=lambda: Reranker(0))
    verifier: Verifier | None = None  # the oidc provider (1.12)
    lookups: Lookups | None = None  # the ldap and authentik group sources (1.12)

    def search_context(self) -> pipeline.Context:
        return pipeline.Context(
            self.config,
            self.pool,
            self.embedders,
            self.query_vectors,
            self.telemetry.tracer,
            self.chats,
            self.expander,
            self.reranker,
        )


def service(request: Request) -> Service:
    svc: Service = request.app.state.service
    return svc


ServiceDep = Annotated[Service, Depends(service)]


async def connection(svc: ServiceDep) -> AsyncIterator[AsyncConnection[Any]]:
    """One transaction per request: committed when the handler succeeds."""
    async with svc.pool.connection() as conn:
        yield conn


ConnDep = Annotated[AsyncConnection[Any], Depends(connection)]


def bearer(headers: Mapping[str, str]) -> str | None:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def authenticate(
    svc: Service, conn: AsyncConnection[Any], token: str | None
) -> Caller | None:
    """The caller a bearer token identifies; providers are tried in order (1.3).

    Raises `IssuerUnavailableError` when an OIDC token's issuer cannot be reached.
    """
    if token is None:
        return None
    for provider in svc.config.auth.providers:
        found = None
        if provider == "token":
            found = await store.authenticate(conn, token, svc.config.auth, svc.static_groups)
        elif provider == "oidc" and svc.verifier is not None and looks_like_jwt(token):
            found = await _oidc(svc, conn, token)
        if found is not None:
            return await svc.lookups.extend(found) if svc.lookups else found
    return None


async def with_agent_token(
    svc: Service, conn: AsyncConnection[Any], who: Caller, headers: Mapping[str, str]
) -> Caller:
    """The caller, reading restricted text in full when an agent vouches for it with its
    own `full_text` token (1.13). It changes nothing else, least of all the collections.

    Raises a 401 `ApiError` for a token that is not valid or lacks the property.
    """
    token = headers.get(AGENT_HEADER)
    if token is None or not svc.config.access.restricted_text.enabled:
        return who
    agent = await store.authenticate(conn, token.strip(), svc.config.auth, svc.static_groups)
    if agent is None or not agent.full_text or agent.token_id is None:
        raise invalid_agent_token()
    trace.get_current_span().set_attribute("pg_retrieve.agent_token.id", agent.token_id)
    return replace(who, agent_token_id=agent.token_id)


async def _oidc(svc: Service, conn: AsyncConnection[Any], token: str) -> Caller | None:
    assert svc.verifier is not None
    auth = svc.config.auth
    try:
        v = await svc.verifier.verify(token)
    except InvalidTokenError as exc:
        log.info("oidc token rejected", extra={"reason": str(exc)})
        return None
    if v.fresh:  # a sign-in, committed on its own whatever the request does (1.12)
        await _sign_in(svc, v.issuer, v.claims)
    found = await store.oidc_caller(conn, auth, svc.static_groups, v.issuer, v.claims)
    if (
        found is None
        and not v.fresh
        and not await store.principal_exists(conn, store.oidc_subject(v.issuer, v.claims))
    ):  # remembered token, principal deleted since: record it again
        await _sign_in(svc, v.issuer, v.claims)
        found = await store.oidc_caller(conn, auth, svc.static_groups, v.issuer, v.claims)
    return found


async def _sign_in(svc: Service, issuer: str, claims: Mapping[str, Any]) -> None:
    async with svc.pool.connection() as c:
        await store.sign_in(c, issuer, svc.config.auth.issuers[issuer], claims)


def issuer_unavailable(exc: IssuerUnavailableError) -> ApiError:
    return ApiError(
        503,
        "issuer_unavailable",
        "the token's issuer cannot be reached; retry later",
        {"issuer": exc.issuer},
        headers={"Retry-After": "60"},
    )


async def caller(request: Request, svc: ServiceDep, conn: ConnDep) -> Caller:
    """The authenticated caller; 401 otherwise, 503 when the token's issuer is down."""
    token = bearer(request.headers)
    try:
        found = await authenticate(svc, conn, token)
    except IssuerUnavailableError as exc:
        raise issuer_unavailable(exc) from exc
    if found is None:
        raise unauthenticated(invalid=token is not None)
    span = trace.get_current_span()
    span.set_attribute("enduser.id", str(found.principal_id))
    span.set_attribute("pg_retrieve.token.label", found.token_label)
    return await with_agent_token(svc, conn, found, request.headers)


CallerDep = Annotated[Caller, Depends(caller)]


async def audit_denied(
    svc: Service, who: Caller, action: str, collection: str | None = None
) -> None:
    """Denied writes are audited in their own transaction, which the request rolls back."""
    async with svc.pool.connection() as conn:
        await store.audit(conn, who.principal_id, action, "denied", collection=collection)
