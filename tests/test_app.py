from __future__ import annotations

import json
from collections.abc import Iterator

import psycopg
import pytest
from fastapi.testclient import TestClient
from helpers import HOST
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg import sql

from pg_retrieve import cli
from pg_retrieve.app import create_app
from pg_retrieve.config import Config
from pg_retrieve.telemetry import Telemetry, setup_telemetry

pytestmark = pytest.mark.db

PARENT_TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{PARENT_TRACE}-00f067aa0ba902b7-01"


@pytest.fixture
def spans() -> InMemorySpanExporter:
    return InMemorySpanExporter()


@pytest.fixture
def config(schema: str) -> Config:
    return Config.model_validate({"database": {"schema": schema}, "server": {"log_format": "json"}})


@pytest.fixture
def telemetry(config: Config, spans: InMemorySpanExporter) -> Iterator[Telemetry]:
    tel = setup_telemetry(config, {}, span_processors=[SimpleSpanProcessor(spans)])
    yield tel
    tel.shutdown()


@pytest.fixture
def client(config: Config, telemetry: Telemetry, test_dsn: str) -> Iterator[TestClient]:
    app = create_app(config, conninfo=test_dsn, telemetry=telemetry)
    with TestClient(app) as c:
        yield c


def test_health_returns_a_trace_id(client: TestClient) -> None:
    r = client.get(f"{HOST}/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}
    trace_id = r.headers["x-trace-id"]
    assert len(trace_id) == 32
    assert int(trace_id, 16)


def test_incoming_trace_is_continued(client: TestClient, spans: InMemorySpanExporter) -> None:
    r = client.get(f"{HOST}/health", headers={"traceparent": TRACEPARENT})
    assert r.headers["x-trace-id"] == PARENT_TRACE
    (span,) = [s for s in spans.get_finished_spans() if s.name == "GET /health"]
    assert format(span.context.trace_id, "032x") == PARENT_TRACE
    assert span.parent is not None
    assert span.attributes is not None
    assert span.attributes["http.route"] == "/health"
    assert span.attributes["http.response.status_code"] == 200


def test_unknown_route_is_not_named_by_its_path(
    client: TestClient, spans: InMemorySpanExporter
) -> None:
    assert client.get("/no/such/thing?q=secret").status_code == 404
    names = [s.name for s in spans.get_finished_spans()]
    assert "GET unmatched" in names
    assert not any("secret" in n or "/no/such" in n for n in names)


def test_ready_after_start(client: TestClient) -> None:
    r = client.get(f"{HOST}/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok", "migrations": "ok", "models": "ok"}


def test_ready_reports_a_schema_behind(
    client: TestClient, conn: psycopg.Connection, schema: str
) -> None:
    conn.execute(sql.SQL("DELETE FROM {}.schema_migrations").format(sql.Identifier(schema)))
    r = client.get(f"{HOST}/ready")
    assert r.status_code == 503
    assert r.json()["migrations"] == "behind"


def test_check_mode_refuses_pending_migrations(
    schema: str, telemetry: Telemetry, test_dsn: str
) -> None:
    cfg = Config.model_validate({"database": {"schema": schema, "migrate": "check"}})
    app = create_app(cfg, conninfo=test_dsn, telemetry=telemetry)
    with pytest.raises(RuntimeError, match="pending migrations"), TestClient(app):
        pass


def test_info(
    client: TestClient,
    config: Config,
    test_dsn: str,
    schema: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert client.get("/v1/info").status_code == 401
    args = ["auth", "--dsn", test_dsn, "--schema", schema]
    assert cli.main([*args, "principal", "create", "eval"]) == 0
    capsys.readouterr()
    assert cli.main([*args, "token", "create", "eval", "--label", "eval"]) == 0
    token = capsys.readouterr().out.splitlines()[0]
    body = client.get("/v1/info", headers={"Authorization": f"Bearer {token}"}).json()
    assert body["config_hash"] == config.config_hash
    assert body["version"]
    assert body["telemetry"] == {"capture_content": False}
    assert set(body["config"]) == {
        "models", "index", "lexical", "search", "prompts", "extensions", "access",
    }  # fmt: skip
    assert body["config"]["access"]["restricted_text"]["enabled"] is False


def test_access_log_line(client: TestClient, capsys: pytest.CaptureFixture[str]) -> None:
    capsys.readouterr()
    trace_id = client.get(f"{HOST}/health", headers={"traceparent": TRACEPARENT}).headers[
        "x-trace-id"
    ]
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]
    (access,) = [ln for ln in lines if ln["logger"] == "pg_retrieve.access"]
    assert access["route"] == "/health"
    assert access["status"] == 200
    assert access["trace_id"] == trace_id
    assert "duration_ms" in access


def test_no_export_without_endpoint(config: Config) -> None:
    tel = setup_telemetry(config, {})
    assert tel.exporting == {"traces": False, "metrics": False, "logs": False}
    tel.shutdown()


def test_per_signal_endpoints(config: Config) -> None:
    logs_on = config.model_copy(
        update={"telemetry": config.telemetry.model_copy(update={"logs": True})}
    )
    env = {"OTEL_EXPORTER_OTLP_METRICS_ENDPOINT": "http://127.0.0.1:9/v1/metrics"}
    tel = setup_telemetry(logs_on, env)
    assert tel.exporting == {"traces": False, "metrics": True, "logs": False}
    tel.meter_provider.shutdown(timeout_millis=100)
    tel.tracer_provider.shutdown()
