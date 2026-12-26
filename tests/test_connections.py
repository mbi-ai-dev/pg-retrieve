"""Pooled connections and transactions of requests (docs/spec.md 1.5, 13.10)."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import API, HOST, Cli, h, token_for
from oidc_issuer import TestIssuer, issuer_config
from psycopg import sql
from test_mcp import HEADERS
from test_search_legs import COLL, MODEL, BagOfWords, corpus  # noqa: F401 (fixture)

from pg_retrieve.chat import Answer

pytestmark = pytest.mark.db


class Models(BagOfWords):
    """Embeds and judges, and looks at the pool and the token rows while it is called."""

    name = "small"

    def __init__(self, conn: psycopg.Connection, schema: str) -> None:
        super().__init__()
        self.conn, self.schema = conn, schema
        self.client: TestClient | None = None
        self.seen: list[tuple[int, bool]] = []  # connections in use, token rows locked

    def look(self) -> None:
        if self.client is None:
            return
        stats = self.client.app.state.service.pool.get_stats()  # type: ignore[attr-defined]
        try:
            self.conn.execute(
                sql.SQL("SELECT 1 FROM {}.tokens FOR UPDATE NOWAIT").format(
                    sql.Identifier(self.schema)
                )
            )
            locked = False
        except psycopg.errors.LockNotAvailable:
            locked = True
        self.seen.append((stats["pool_size"] - stats["pool_available"], locked))

    async def embed(self, texts: Any) -> list[list[float]]:
        self.look()
        return await super().embed(texts)

    async def complete(self, system: str, user: str, **kw: Any) -> Answer:
        self.look()
        return Answer("Yes", [("Yes", -0.01), ("no", -5.0)])


@pytest.fixture
def models(conn: psycopg.Connection, schema: str) -> Models:
    return Models(conn, schema)


@pytest.fixture
def embedders(models: Models) -> dict[str, Any]:
    return {"bow": models}


@pytest.fixture
def chats(models: Models) -> dict[str, Any]:
    return {"small": models}


@pytest.fixture
def idp() -> TestIssuer:
    return TestIssuer()


@pytest.fixture
def oidc_transport(idp: TestIssuer) -> Any:
    return idp.transport


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    chat = {"backend": "openai", "endpoint": "gw", "model": "m"}
    return {
        # with one connection, anything that holds it and wants another waits for itself
        "database": {"pool_min": 1, "pool_max": 1},
        "auth": {"providers": ["token", "oidc"], "issuers": {"test": issuer_config()}},
        "models": {
            "endpoints": {"gw": {"base_url": "http://unused"}},
            "embedding": {"bow": MODEL},
            "chat": {"small": chat},
        },
        "index": {
            "defaults": {"embedding": "bow", "normaliser": "physics", "lexicon": "physics@latest"}
        },
        "search": {"rerank": {"model": "small"}, "timeout_ms": 5000},
    }


SEARCH = {"lex": ["charm"], "vec": ["charm quark lifetime"], "rerank": True}


def mcp_search(client: TestClient, token: str) -> Any:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "search", "arguments": SEARCH}}  # fmt: skip
    return client.post(f"{HOST}/mcp", json=body, headers={**HEADERS, **h(token)})


def age_tokens(conn: psycopg.Connection, schema: str) -> None:
    conn.execute(
        sql.SQL("UPDATE {}.tokens SET last_used_at = now() - interval '5 min'").format(
            sql.Identifier(schema)
        )
    )


@pytest.mark.usefixtures("corpus")
def test_a_search_holds_nothing_during_model_calls(
    client: TestClient,
    root: str,
    models: Models,
    conn: psycopg.Connection,
    schema: str,
) -> None:
    age_tokens(conn, schema)  # so that the search updates last_used_at
    models.client = client
    r = client.post("/search", json=SEARCH, headers=h(root))
    assert r.status_code == 200, r.text
    assert r.json()["stages"]["rerank"] == "ok"
    age_tokens(conn, schema)
    r = mcp_search(client, root)
    assert r.json()["result"]["isError"] is False, r.text
    r = client.post(f"/collections/{COLL}/index:embed", json={"inputs": ["charm"]}, headers=h(root))
    assert r.status_code == 200, r.text
    assert len(models.seen) > 4
    assert set(models.seen) == {(0, False)}


@pytest.mark.usefixtures("corpus")
def test_many_searches_at_once(client: TestClient, root: str) -> None:
    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url=API, timeout=30) as c:
            calls = [c.post("/search", json=SEARCH, headers=h(root)) for _ in range(12)]
            return [r.status_code for r in await asyncio.gather(*calls)]

    assert client.portal is not None
    assert client.portal.call(run) == [200] * 12


def test_sign_in_and_refusals_need_one_connection(
    client: TestClient, run_cli: Cli, idp: TestIssuer, conn: psycopg.Connection, schema: str
) -> None:
    jwt = idp.token()
    assert client.get("/me", headers=h(jwt)).status_code == 200
    # a remembered token whose principal is gone is recorded again
    conn.execute(sql.SQL("DELETE FROM {}.principals").format(sql.Identifier(schema)))
    assert client.get("/me", headers=h(jwt)).status_code == 200
    ann = token_for(run_cli, "ann")
    r = client.post("/collections", json={"name": "x"}, headers=h(ann))
    assert r.status_code == 403
    rows = conn.execute(
        sql.SQL("SELECT action, outcome, collection FROM {}.audit WHERE outcome = 'denied'").format(
            sql.Identifier(schema)
        )
    ).fetchall()
    assert rows == [("collection.create", "denied", "x")]


@pytest.mark.usefixtures("corpus")
def test_a_write_is_committed_before_the_answer(
    client: TestClient,
    root: str,
    conn: psycopg.Connection,
    schema: str,
) -> None:
    count = sql.SQL("SELECT count(*) FROM {}.documents WHERE doc_id = 'new'").format(
        sql.Identifier(schema)
    )
    seen: list[Any] = []

    async def watched(scope: Any, receive: Any, send: Any) -> None:
        async def look(message: Any) -> None:
            if message["type"] == "http.response.start":
                seen.append(conn.execute(count).fetchone())  # on another connection
            await send(message)

        await client.app(scope, receive, look)

    async def put() -> int:
        transport = httpx.ASGITransport(app=watched)
        async with httpx.AsyncClient(transport=transport, base_url=API) as c:
            r = await c.put(
                f"/collections/{COLL}/documents/new", json={"text": "# New\n"}, headers=h(root)
            )
            return r.status_code

    assert client.portal is not None
    assert client.portal.call(put) == 200
    assert seen == [(1,)]


@pytest.mark.usefixtures("corpus")
def test_a_failed_commit_is_not_a_success(
    client: TestClient,
    root: str,
    conn: psycopg.Connection,
    schema: str,
) -> None:
    conn.execute(
        sql.SQL(
            "CREATE FUNCTION {s}.refuse() RETURNS trigger LANGUAGE plpgsql AS"
            " $$ BEGIN RAISE EXCEPTION 'refused at commit'; END $$;"
            " CREATE CONSTRAINT TRIGGER refuse AFTER INSERT ON {s}.documents"
            " DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {s}.refuse()"
        ).format(s=sql.Identifier(schema))
    )
    path = f"/collections/{COLL}/documents/new"

    async def put() -> int:
        transport = httpx.ASGITransport(app=client.app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=API) as c:
            return (await c.put(path, json={"text": "# New\n"}, headers=h(root))).status_code

    assert client.portal is not None
    assert client.portal.call(put) == 500
    assert client.get(path, headers=h(root)).status_code == 404
