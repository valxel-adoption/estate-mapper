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


def test_exception_frames_exclude_message_source_and_paths():
    import sys

    try:
        raise ValueError("SYNTHETIC_782")
    except ValueError as exc:
        record = logging.LogRecord("test", logging.ERROR, __file__, 1, "failed %s", (exc,), sys.exc_info())
        line = telemetry.JsonFormatter().format(record)
    assert "SYNTHETIC_782" not in line and __file__ not in line
    error = json.loads(line)["exception"]
    assert error["type"] == "ValueError"
    assert error["frames"][-1]["function"] == "test_exception_frames_exclude_message_source_and_paths"
    assert error["frames"][-1]["line"] > 0


@pytest.mark.parametrize("fault", ["repo", "join", "escape"])
def test_failed_attempt_once(otel, monkeypatch, fault):
    from valxel_estate_mapper.jobs import fail_interrupted
    from valxel_estate_mapper.models import JobStage

    store = InMemoryStore()
    runner = Runner(store, StubClient())
    job = new_job([RepoScope(repo="x")] if fault == "repo" else [])
    store.save_job(job)

    def fail(*args):
        raise RuntimeError("SYNTHETIC_782")

    monkeypatch.setattr(runner, {"repo": "_repo_span", "join": "rejoin", "escape": "_run"}[fault], fail)
    if fault == "escape":
        with pytest.raises(RuntimeError, match="SYNTHETIC_782"):
            runner.run(job)
    else:
        runner.run(job)
    assert store.get_job(job.job_id).stage == JobStage.FAILED
    assert fail_interrupted(store) == 0
    span = next(s for s in otel[0].get_finished_spans() if s.name == "estate_mapper.job")
    assert span.status.status_code.name == "ERROR" and span.attributes["outcome"] == "failed"
    assert "SYNTHETIC_782" not in span.to_json()
    metrics = _metrics(otel[1])
    for name in ("estate_mapper.jobs", "estate_mapper.job.duration"):
        assert metrics[name] == [({"outcome": "failed"}, 1)]


def test_recovery_is_terminal_even_with_late_worker(otel):
    from valxel_estate_mapper.jobs import fail_interrupted
    from valxel_estate_mapper.models import JobStage

    store = InMemoryStore()
    job = new_job([])
    store.save_job(job)
    assert fail_interrupted(store) == 1
    assert fail_interrupted(store) == 0
    Runner(store, StubClient()).run(job)
    assert store.get_job(job.job_id).stage == JobStage.FAILED
    metrics = _metrics(otel[1])
    assert metrics["estate_mapper.jobs.interrupted"] == [({}, 1)]
    for name in ("estate_mapper.jobs", "estate_mapper.job.duration"):
        assert metrics[name] == [({"outcome": "interrupted"}, 1)]


def test_broken_counter_does_not_mask_original_failure(otel, monkeypatch):
    runner = Runner(InMemoryStore(), StubClient())

    def fail(*args):
        raise ValueError("original")

    def broken(*args, **kwargs):
        raise RuntimeError("counter")

    monkeypatch.setattr(runner, "_run", fail)
    monkeypatch.setattr(telemetry, "count", broken)
    with pytest.raises(ValueError, match="original"):
        runner.run(new_job([]))
    assert _metrics(otel[1])["estate_mapper.job.duration"] == [({"outcome": "failed"}, 1)]
