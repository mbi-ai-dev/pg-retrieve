"""Fixtures for tests against a disposable PostgreSQL 17 with pgvector (docs/spec.md 9.4).

The database comes only from PGR_TEST_DSN, which must set every connection parameter,
so the libpq variables of a developer's shell (often a real instance) are never used.
`scripts/test-db.sh` starts a suitable local container. Without PGR_TEST_DSN the
database tests are skipped, unless PGR_TEST_REQUIRE_DB is set (CI), where they fail.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import API, Cli, token_for
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg import sql

from pg_retrieve import cli
from pg_retrieve.app import create_app
from pg_retrieve.config import Config
from pg_retrieve.telemetry import setup_telemetry

REQUIRED_KEYS = ("host", "port", "user", "dbname", "sslmode")


def _dsn() -> str | None:
    dsn = os.environ.get("PGR_TEST_DSN")
    if not dsn:
        if os.environ.get("PGR_TEST_REQUIRE_DB"):
            pytest.fail("PGR_TEST_REQUIRE_DB is set but PGR_TEST_DSN is not")
        return None
    given = psycopg.conninfo.conninfo_to_dict(dsn)
    missing = [k for k in REQUIRED_KEYS if k not in given]
    if missing:
        pytest.fail(f"PGR_TEST_DSN must set {', '.join(missing)} explicitly")
    return dsn


@pytest.fixture(scope="session")
def test_dsn() -> str:
    dsn = _dsn()
    if dsn is None:
        pytest.skip("no test database: set PGR_TEST_DSN (see scripts/test-db.sh)")
    return dsn


@pytest.fixture
def conn(test_dsn: str) -> Iterator[psycopg.Connection]:
    with psycopg.connect(test_dsn, autocommit=True) as c:
        yield c


@pytest.fixture
def schema(conn: psycopg.Connection) -> Iterator[str]:
    """A fresh schema name, dropped after the test."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    yield name
    conn.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(name)))


# the service with authentication -------------------------------------------------------


@pytest.fixture
def config_overrides() -> dict[str, Any]:
    """Extra configuration for `client`; a test module overrides this fixture."""
    return {}


@pytest.fixture
def embedders() -> dict[str, Any] | None:
    """Embedders for `client` instead of the configured ones; a test module overrides it."""
    return None


@pytest.fixture
def chats() -> dict[str, Any] | None:
    """Chat models for `client` instead of the configured ones; a test module overrides it."""
    return None


@pytest.fixture
def oidc_transport() -> Any:
    """The transport for OIDC discovery and JWKS requests of `client` (1.12)."""
    return None


@pytest.fixture
def ldap_connect() -> Any:
    """LDAP connection factories by source key for `client` (1.12)."""
    return None


@pytest.fixture
def spans() -> InMemorySpanExporter:
    """The spans `client` finished (15.3)."""
    return InMemorySpanExporter()


@pytest.fixture
def client(
    schema: str,
    test_dsn: str,
    config_overrides: dict[str, Any],
    embedders: dict[str, Any] | None,
    chats: dict[str, Any] | None,
    spans: InMemorySpanExporter,
    oidc_transport: Any,
    ldap_connect: Any,
) -> Iterator[TestClient]:
    """The service on a fresh schema; `root` and the group `local:ops` are admins."""
    base: dict[str, Any] = {
        "database": {"schema": schema},
        "auth": {"admins": ["root", "local:ops"]},
        "ingest": {"embed_concurrency": 0},  # tests drive the queue themselves
        "lexical": {"bm25": {"check_interval_s": 0}},  # and the statistics refresh
    }
    config = Config.model_validate(_merge(base, config_overrides))
    tel = setup_telemetry(config, {}, span_processors=[SimpleSpanProcessor(spans)])
    app = create_app(
        config,
        conninfo=test_dsn,
        telemetry=tel,
        embedders=embedders,
        chats=chats,
        oidc_transport=oidc_transport,
        ldap_connect=ldap_connect,
    )
    with TestClient(app, base_url=API) as c:
        yield c
    tel.shutdown()


def _merge(base: dict[str, Any], top: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in top.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@pytest.fixture
def run_cli(
    client: TestClient, schema: str, test_dsn: str, capsys: pytest.CaptureFixture[str]
) -> Cli:
    """Run `pg-retrieve auth ...` against the test schema; returns its output."""

    def run(*args: str) -> str:
        capsys.readouterr()
        code = cli.main(["auth", "--dsn", test_dsn, "--schema", schema, *args])
        out = capsys.readouterr()
        assert code == 0, out.err
        return out.out.strip()

    return run


@pytest.fixture
def root(run_cli: Cli) -> str:
    return token_for(run_cli, "root")
