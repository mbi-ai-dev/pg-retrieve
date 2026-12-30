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

from pg_retrieve import plain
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


async def storable_parameters(request: Request) -> None:
    """422 for a NUL character in the path or the query, which no stored value has (11.1)."""
    given = [("path", *p) for p in request.path_params.items()]
    given += [("query", *p) for p in request.query_params.multi_items()]
    for where, name, value in given:
        if (what := plain.unstorable(value)) is not None and plain.unstorable(name) is None:
            detail = {"errors": [{"loc": [where, name], "message": what}]}
            raise ApiError(422, "invalid", "the request is not valid", detail)


def bearer(headers: Mapping[str, str]) -> str | None:
    value = headers.get("authorization", "")
    scheme, _, token = value.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


async def authenticate(svc: Service, token: str | None) -> Caller | None:
    """The caller a bearer token identifies; providers are tried in order (1.3).

    Every step takes a connection of its own and returns it, so the caller of this must
    not hold one (1.5).

    Raises `IssuerUnavailableError` when an OIDC token's issuer cannot be reached.
    """
    if token is None:
        return None
    for provider in svc.config.auth.providers:
        found = None
        if provider == "token":
            found = await _pgr_token(svc, token)
        elif provider == "oidc" and svc.verifier is not None and looks_like_jwt(token):
            found = await _oidc(svc, token)
        if found is not None:
            return await svc.lookups.extend(found) if svc.lookups else found
    return None


async def _pgr_token(svc: Service, token: str) -> Caller | None:
    async with svc.pool.connection() as conn:
        return await store.authenticate(conn, token, svc.config.auth, svc.static_groups)


async def with_agent_token(svc: Service, who: Caller, headers: Mapping[str, str]) -> Caller:
    """The caller, reading restricted text in full when an agent vouches for it with its
    own `full_text` token (1.13). It changes nothing else, least of all the collections.

    Raises a 401 `ApiError` for a token that is not valid or lacks the property.
    """
    token = headers.get(AGENT_HEADER)
    if token is None or not svc.config.access.restricted_text.enabled:
        return who
    agent = await _pgr_token(svc, token.strip())
    if agent is None or not agent.full_text or agent.token_id is None:
        raise invalid_agent_token()
    trace.get_current_span().set_attribute("pg_retrieve.agent_token.id", agent.token_id)
    return replace(who, agent_token_id=agent.token_id)


async def _oidc(svc: Service, token: str) -> Caller | None:
    assert svc.verifier is not None
    auth = svc.config.auth
    try:
        v = await svc.verifier.verify(token)
    except InvalidTokenError as exc:
        log.info("oidc token rejected", extra={"reason": str(exc)})
        return None
    if v.fresh:  # a sign-in, committed on its own whatever the request does (1.12)
        await _sign_in(svc, v.issuer, v.claims)
    async with svc.pool.connection() as conn:
        found = await store.oidc_caller(conn, auth, svc.static_groups, v.issuer, v.claims)
        if (
            found is not None
            or v.fresh
            or await store.principal_exists(conn, store.oidc_subject(v.issuer, v.claims))
        ):
            return found
    # a remembered token whose principal was deleted since: record it again
    await _sign_in(svc, v.issuer, v.claims)
    async with svc.pool.connection() as conn:
        return await store.oidc_caller(conn, auth, svc.static_groups, v.issuer, v.claims)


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


async def caller(request: Request, svc: ServiceDep) -> Caller:
    """The authenticated caller; 401 otherwise, 503 when the token's issuer is down."""
    token = bearer(request.headers)
    try:
        found = await authenticate(svc, token)
    except IssuerUnavailableError as exc:
        raise issuer_unavailable(exc) from exc
    if found is None:
        raise unauthenticated(invalid=token is not None)
    span = trace.get_current_span()
    span.set_attribute("enduser.id", str(found.principal_id))
    span.set_attribute("pg_retrieve.token.label", found.token_label)
    return await with_agent_token(svc, found, request.headers)


CallerDep = Annotated[Caller, Depends(caller)]


async def connection(svc: ServiceDep, _: CallerDep) -> AsyncIterator[AsyncConnection[Any]]:
    """One transaction per request, taken after authentication has returned its own
    connections, and committed before the response is sent (1.5)."""
    async with svc.pool.connection() as conn:
        yield conn


ConnDep = Annotated[AsyncConnection[Any], Depends(connection, scope="function")]
