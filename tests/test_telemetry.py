"""Traces, metrics and logs: a job's spans join the caller's trace and carry structure only."""

from __future__ import annotations

import json
import logging

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from valxel_estate_mapper import telemetry
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import RepoScope
from valxel_estate_mapper.store import InMemoryStore

TRACE = "4bf92f3577b34da6a3ce929d0e0e4736"
TOOL_SPAN = "00f067aa0ba902b7"


@pytest.fixture
def otel():
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(spans))
    telemetry.use(provider.get_tracer("t"), MeterProvider(metric_readers=[reader]).get_meter("t"))
    yield spans, reader
    telemetry._tracer = None
    telemetry._instruments.clear()


def _metrics(reader) -> dict[str, list]:
    out: dict[str, list] = {}
    for rm in reader.get_metrics_data().resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                out[m.name] = [
                    (dict(p.attributes), getattr(p, "value", getattr(p, "count", None))) for p in m.data.data_points
                ]
    return out


def test_a_jobs_spans_join_the_tools_trace_and_carry_no_code(otel, estate):
    spans, reader = otel
    parent = telemetry.extract({"traceparent": f"00-{TRACE}-{TOOL_SPAN}-01"})
    job = Runner(InMemoryStore(), StubClient()).run(new_job([RepoScope(repo=str(estate["orders"]))]), parent=parent)

    got = {s.name: s for s in spans.get_finished_spans()}
    assert {"estate_mapper.job", "estate_mapper.repo", "estate_mapper.model_call"} <= set(got)
    assert all(format(s.context.trace_id, "032x") == TRACE for s in spans.get_finished_spans())
    assert format(got["estate_mapper.job"].parent.span_id, "016x") == TOOL_SPAN
    assert got["estate_mapper.repo"].parent.span_id == got["estate_mapper.job"].context.span_id
    assert got["estate_mapper.job"].attributes["outcome"] == "done"
    assert got["estate_mapper.job"].attributes["units"] == job.counts.units > 0
    for s in spans.get_finished_spans():  # ids, names, counts: never a path or a line of code
        assert not any("/src" in str(v) or ".java" in str(v) or "\n" in str(v) for v in s.attributes.values())

    m = _metrics(reader)
    assert m["estate_mapper.jobs"] == [({"outcome": "done"}, 1)]
    assert sum(n for attrs, n in m["estate_mapper.units"] if attrs["result"] == "valid") == job.counts.valid


def test_a_failed_repo_marks_its_span_by_the_errors_type_only(otel, tmp_path):
    spans, _ = otel
    Runner(InMemoryStore(), StubClient()).run(new_job([RepoScope(repo=str(tmp_path / "missing"))]))
    repo = next(s for s in spans.get_finished_spans() if s.name == "estate_mapper.repo")
    assert repo.status.description == "ValueError" and not repo.events  # no message: it can quote paths
    job = next(s for s in spans.get_finished_spans() if s.name == "estate_mapper.job")
    assert job.attributes["outcome"] == "failed"


def test_off_without_an_endpoint_and_logs_are_json_with_the_trace(monkeypatch, capsys, estate):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert telemetry.setup() is False and telemetry.extract({"traceparent": "00-x-y-01"}) is None
    Runner(InMemoryStore(), StubClient()).run(new_job([RepoScope(repo=str(estate["orders"]))]))  # nothing to export

    telemetry.json_logs()
    logging.getLogger("valxel_estate_mapper.jobs").info("mapping job j1 started: 1 repos")
    line = json.loads(capsys.readouterr().err.strip().splitlines()[-1])
    assert line["level"] == "INFO" and line["message"] == "mapping job j1 started: 1 repos" and "trace_id" not in line
