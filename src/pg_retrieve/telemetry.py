"""Traces, metrics and logs (docs/spec.md section 15).

The exporters are configured by the standard OTEL_* variables, which the SDK reads
itself. A signal is exported only when an endpoint for it is set; otherwise nothing
leaves the process. Telemetry carries ids and numbers; content only when
telemetry.capture_content is on (15.5), which the callers check.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from opentelemetry import metrics, trace
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

import pg_retrieve
from pg_retrieve.config import Config

SERVICE_NAME = "pg-retrieve"
INSTRUMENTATION = "pg_retrieve"


def endpoint_set(signal: str, env: Mapping[str, str]) -> bool:
    """Whether an OTLP endpoint is configured for `signal` (traces, metrics or logs)."""
    return bool(
        env.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
        or env.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    )


@dataclass
class Telemetry:
    """The providers of one service instance. `shutdown` flushes and stops exporters."""

    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    logger_provider: LoggerProvider | None
    capture_content: bool
    exporting: dict[str, bool] = field(default_factory=dict)

    @property
    def tracer(self) -> trace.Tracer:
        return self.tracer_provider.get_tracer(INSTRUMENTATION, pg_retrieve.__version__)

    @property
    def meter(self) -> metrics.Meter:
        return self.meter_provider.get_meter(INSTRUMENTATION, pg_retrieve.__version__)

    def shutdown(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()
        if self.logger_provider is not None:
            self.logger_provider.shutdown()


def setup_telemetry(
    config: Config,
    env: Mapping[str, str] | None = None,
    *,
    span_processors: list[SpanProcessor] | None = None,
    metric_readers: list[MetricReader] | None = None,
) -> Telemetry:
    """Build the providers. Extra processors and readers are for tests."""
    env = os.environ if env is None else env
    resource = Resource.create(
        {"service.name": env.get("OTEL_SERVICE_NAME", SERVICE_NAME)}
        | {"service.version": pg_retrieve.__version__}
    )
    exporting = {s: endpoint_set(s, env) for s in ("traces", "metrics", "logs")}

    tracer_provider = TracerProvider(resource=resource)
    if exporting["traces"]:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    for proc in span_processors or []:
        tracer_provider.add_span_processor(proc)

    readers = list(metric_readers or [])
    exporting["metrics"] = exporting["metrics"] and config.telemetry.metrics
    if exporting["metrics"]:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

        readers.append(PeriodicExportingMetricReader(OTLPMetricExporter()))
    meter_provider = MeterProvider(resource=resource, metric_readers=readers)

    logger_provider = None
    exporting["logs"] = exporting["logs"] and config.telemetry.logs
    if exporting["logs"]:
        from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter

        logger_provider = LoggerProvider(resource=resource)
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))

    return Telemetry(
        tracer_provider,
        meter_provider,
        logger_provider,
        config.telemetry.capture_content,
        exporting,
    )


# logs (15.4) -------------------------------------------------------------------------

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"color_message"}  # uvicorn's ANSI copy


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the ids of the current span."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "message": record.getMessage(),
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:
            out["trace_id"] = format(ctx.trace_id, "032x")
            out["span_id"] = format(ctx.span_id, "016x")
        for key, value in vars(record).items():
            if key not in _STANDARD and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return json.dumps(out, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        ctx = trace.get_current_span().get_span_context()
        trace_part = f" trace={ctx.trace_id:032x}" if ctx.is_valid else ""
        return f"{record.levelname:<7} {record.name}: {record.getMessage()}{trace_part}"


_SEVERITIES = (
    (logging.CRITICAL, SeverityNumber.FATAL, "FATAL"),
    (logging.ERROR, SeverityNumber.ERROR, "ERROR"),
    (logging.WARNING, SeverityNumber.WARN, "WARN"),
    (logging.INFO, SeverityNumber.INFO, "INFO"),
)


class OtlpHandler(logging.Handler):
    """Passes log records to an OpenTelemetry logger provider.

    The SDK has no such handler since 1.46. The SDK adds the ids of the current span.
    """

    def __init__(self, provider: LoggerProvider) -> None:
        super().__init__()
        self._provider = provider

    def emit(self, record: logging.LogRecord) -> None:
        try:
            number, text = next(
                ((n, t) for level, n, t in _SEVERITIES if record.levelno >= level),
                (SeverityNumber.DEBUG, "DEBUG"),
            )
            attributes: dict[str, Any] = {
                key: value
                for key, value in vars(record).items()
                if key not in _STANDARD and not key.startswith("_") and value is not None
            }
            attributes["code.file.path"] = record.pathname
            attributes["code.function.name"] = record.funcName
            attributes["code.line.number"] = record.lineno
            self._provider.get_logger(record.name).emit(
                timestamp=int(record.created * 1e9),
                observed_timestamp=time.time_ns(),
                severity_number=number,
                severity_text=text,
                body=record.getMessage(),
                attributes=attributes,
                exception=record.exc_info[1] if record.exc_info else None,
            )
        except Exception:
            self.handleError(record)


class _StdoutHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """Writes to whatever sys.stdout is at the time, not when the handler was made."""

    @property
    def stream(self) -> Any:
        return sys.stdout

    @stream.setter
    def stream(self, _: Any) -> None:
        pass


def setup_logging(config: Config, telemetry: Telemetry | None = None) -> None:
    """Configure the root logger: standard output, plus OTLP when exporting logs."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_pg_retrieve", False):
            root.removeHandler(handler)
    stream = _StdoutHandler()
    stream.setFormatter(JsonFormatter() if config.server.log_format == "json" else TextFormatter())
    handlers: list[logging.Handler] = [stream]
    if telemetry is not None and telemetry.logger_provider is not None:
        handlers.append(OtlpHandler(telemetry.logger_provider))
    for handler in handlers:
        handler._pg_retrieve = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(config.server.log_level.upper())
