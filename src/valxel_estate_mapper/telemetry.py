"""Traces, metrics and logs (OpenTelemetry), structure only.

Spans: `estate_mapper.job` (one per job, a child of the tool's span when the tool sends a
`traceparent`), `estate_mapper.repo` under it, and `estate_mapper.model_call` for each live model
call. Metrics: jobs by outcome and their duration, units by result (cached, valid, needs_review),
model calls, tokens, and jobs failed as interrupted.

What they carry is structure only, the tool's `none` data class: ids, repo names, counts, tokens,
timings and outcomes. Never code, file paths, prompts or model output: the code is the customer's.

Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set and the `telemetry` extra is installed; the standard
OTEL_* variables configure the exporters. Logs are one JSON object per line, with the trace id when
there is a span.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import traceback
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

log = logging.getLogger(__name__)

_tracer: Any = None
_instruments: dict[str, Any] = {}


def setup(service: str = "estate-mapper") -> bool:
    """Start exporting, if an endpoint is set and the SDK is installed. Safe to call twice."""
    global _tracer
    if _tracer is not None:
        return True
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False
    try:
        from opentelemetry import metrics, trace
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ImportError:
        log.warning("OTEL_EXPORTER_OTLP_ENDPOINT is set but the telemetry extra isn't installed: nothing is exported")
        return False
    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME", service)})
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    metrics.set_meter_provider(
        MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())])
    )
    use(trace.get_tracer("valxel_estate_mapper"), metrics.get_meter("valxel_estate_mapper"))
    return True


def use(tracer: Any, meter: Any) -> None:
    """Record with this tracer and meter (setup's, or a test's)."""
    global _tracer
    _tracer = tracer
    _instruments.clear()
    _instruments.update(
        {
            "jobs": meter.create_counter("estate_mapper.jobs", description="Jobs finished, by outcome"),
            "job.duration": meter.create_histogram("estate_mapper.job.duration", unit="s"),
            "units": meter.create_counter("estate_mapper.units", description="Units, by result"),
            "model_calls": meter.create_counter("estate_mapper.model_calls"),
            "tokens": meter.create_counter("estate_mapper.tokens", description="Model tokens, by direction"),
            "interrupted": meter.create_counter("estate_mapper.jobs.interrupted"),
        }
    )


@contextmanager
def span(name: str, parent: Any = None, **attrs: Any) -> Iterator[Any]:
    """A span (None when off). An exception inside marks it failed, by its type only (its message
    can quote the customer's code or paths), and goes on up."""
    if _tracer is None:
        yield None
        return
    from opentelemetry.trace import Status, StatusCode

    with _tracer.start_as_current_span(
        name, context=parent, attributes=_clean(attrs), record_exception=False, set_status_on_exception=False
    ) as s:
        try:
            yield s
        except BaseException as exc:
            s.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            raise


def set_attrs(s: Any, **attrs: Any) -> None:
    if s is not None:
        s.set_attributes(_clean(attrs))


def set_current(**attrs: Any) -> None:
    """Attributes on the span in progress."""
    if _tracer is not None:
        from opentelemetry import trace

        trace.get_current_span().set_attributes(_clean(attrs))


def count(name: str, n: int = 1, **attrs: Any) -> None:
    if name in _instruments and n:
        _instruments[name].add(n, _clean(attrs))


def record(name: str, value: float, **attrs: Any) -> None:
    if name in _instruments:
        _instruments[name].record(value, _clean(attrs))


def extract(headers: Mapping[str, str]) -> Any:
    """The caller's trace context from its `traceparent` header, or None."""
    if _tracer is None or not headers.get("traceparent"):
        return None
    from opentelemetry.propagate import extract as _extract

    return _extract({"traceparent": headers["traceparent"]})


def bind(fn: Callable[..., Any]) -> Callable[..., Any]:
    """fn, run in the current context wherever it runs: threads don't inherit the span otherwise."""
    ctx = contextvars.copy_context()
    return lambda *a, **kw: ctx.copy().run(fn, *a, **kw)  # a copy per call: threads can't share one


def _clean(attrs: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in attrs.items() if isinstance(v, (str, bool, int, float))}


def _trace_id() -> str:
    if _tracer is None:
        return ""
    from opentelemetry import trace

    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else ""


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "time": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "message": "exception" if record.exc_info else record.getMessage(),
        }
        if tid := _trace_id():
            out["trace_id"] = tid
        if record.exc_info:
            kind, _, tb = record.exc_info
            # Never format exceptions or source lines. Messages, arguments and paths may contain customer data.
            out["exception"] = {
                "type": kind.__name__ if kind else "Unknown",
                "frames": [{"function": frame.f_code.co_name, "line": line} for frame, line in traceback.walk_tb(tb)],
            }
        return json.dumps(out)


def json_logs(level: int = logging.INFO) -> None:
    """One JSON object per line on stderr, for the service."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=level, handlers=[handler], force=True)


def terminal(outcome: str, seconds: float, span: Any = None, **attrs: Any) -> None:
    """Independent best-effort instruments. Never replace the job's exception with a telemetry error."""
    from contextlib import suppress

    with suppress(Exception):
        if span is not None and outcome != "done":
            from opentelemetry.trace import Status, StatusCode

            span.set_status(Status(StatusCode.ERROR, outcome))
        set_attrs(span, outcome=outcome, **attrs)
    with suppress(Exception):
        count("jobs", outcome=outcome)
    with suppress(Exception):
        record("job.duration", max(0.0, seconds), outcome=outcome)
    if outcome == "interrupted":
        with suppress(Exception):
            count("interrupted")
