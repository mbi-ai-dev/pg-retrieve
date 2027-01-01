"""The OTLP log handler (docs/spec.md section 15.4)."""

from __future__ import annotations

import logging

from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor
from opentelemetry.sdk.trace import TracerProvider

from pg_retrieve.telemetry import OtlpHandler


def test_otlp_handler_exports_records_with_span_ids_and_exceptions() -> None:
    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = logging.Logger("pg_retrieve.test")
    logger.addHandler(OtlpHandler(provider))

    with TracerProvider().get_tracer("test").start_as_current_span("request") as span:
        logger.warning("took %d ms", 12, extra={"route": "/v1/search", "principal": None})
    try:
        raise ValueError("broken")
    except ValueError:
        logger.exception("failed")

    first, second = (item.log_record for item in exporter.get_finished_logs())
    assert first.body == "took 12 ms"
    assert (first.severity_number, first.severity_text) == (SeverityNumber.WARN, "WARN")
    assert first.trace_id == span.get_span_context().trace_id
    assert first.span_id == span.get_span_context().span_id
    assert first.attributes is not None
    assert first.attributes["route"] == "/v1/search"
    assert "principal" not in first.attributes
    assert "msg" not in first.attributes
    assert second.severity_number == SeverityNumber.ERROR
    assert second.attributes is not None
    assert second.attributes["exception.type"] == "ValueError"
    assert second.attributes["exception.message"] == "broken"
    assert "ValueError: broken" in str(second.attributes["exception.stacktrace"])
