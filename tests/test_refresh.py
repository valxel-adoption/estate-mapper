from datetime import timedelta

import pytest

from valxel_estate_mapper.evidence import Refresh, merge, status
from valxel_estate_mapper.models import utcnow


def batch(domain, t, complete=True, empty=False):
    return Refresh(
        version=2,
        domain=domain,
        sources=[
            dict(
                source="jaeger",
                observed_at=t,
                fetched_at=t,
                window="7d",
                complete=complete,
                facts=[] if empty else [dict(source="a", target="b", kind="http", detail="GET", window="7d")],
            )
        ],
    )


def test_ordering_partial_empty_and_replay():
    now = utcnow()
    old = now - timedelta(days=3)
    state = merge({}, batch("a", old), now)
    assert status(state, now)["a/jaeger"]["state"] == "stale"
    state = merge(state, batch("b", now), now)
    state = merge(state, batch("a", now, False, True), now)
    assert len(state["a/jaeger"].facts) == 1
    assert status(state, now)["a/jaeger"]["state"] == "partial"
    assert status(state, now)["b/jaeger"]["state"] == "fresh"
    state = merge(state, batch("a", now, True, True), now)
    assert state["a/jaeger"].facts == []
    assert merge(state, batch("a", now, True, True), now + timedelta(hours=1)) == state
    with pytest.raises(ValueError):
        merge(state, batch("a", old), now)
    assert status(state, now + timedelta(days=3))["b/jaeger"]["state"] == "stale"


def test_api_refresh_persistence_and_expiry(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from valxel_estate_mapper import evidence, readiness
    from valxel_estate_mapper.api import create_app
    from valxel_estate_mapper.extract import StubClient
    from valxel_estate_mapper.jobs import Runner
    from valxel_estate_mapper.models import ComponentSummary, RepoSnapshot
    from valxel_estate_mapper.store import FileStore

    now = utcnow()
    store = FileStore(tmp_path)
    summaries = [ComponentSummary(repo="demo", component=c, units=[]) for c in ("a", "b")]
    store.put_snapshot(RepoSnapshot(repo="demo", source="demo", commit="c", job_id="j", summaries=summaries))
    client = TestClient(create_app(store, Runner(store, StubClient()), api_key="k"))
    path = "/v1/estate/runtime"
    auth = {"Authorization": "Bearer k"}

    def send(b):
        return client.post(path, headers=auth, json=b.model_dump(mode="json"))

    assert client.get("/v1/estate/health").status_code in (401, 403)
    assert send(batch("shop", now)).status_code == 200
    assert send(batch("shop", now - timedelta(days=1))).status_code == 409
    graph = FileStore(tmp_path).get_estate()
    assert graph.edges[0].runtime.value == "runtime_only"
    assert "observations" not in graph.model_dump()
    monkeypatch.setattr(evidence, "utcnow", lambda: now + timedelta(days=2))
    graph = FileStore(tmp_path).get_estate()
    assert graph.edges == []
    assert readiness._runtime({"demo/a"}, graph)["status"] == "fail"
    assert client.get("/v1/estate/health", headers=auth).json()["sources"]["shop/jaeger"]["state"] == "stale"


def test_service_graph_volume_wins_and_partial_does_not_erase_history():
    from valxel_estate_mapper.evidence import build
    from valxel_estate_mapper.models import ComponentSummary

    now = utcnow()
    summaries = [ComponentSummary(repo="demo", component=c, units=[]) for c in ("a", "b")]
    refresh = batch("shop", now)
    trace = refresh.sources[0]
    trace.facts[0].calls_per_min = 5
    assert build(summaries, merge({}, refresh, now), now).edges[0].calls_per_min is None
    pair = trace.model_copy(deep=True)
    pair.source = "service_graph"
    pair.facts[0].calls_per_min = 500
    refresh.sources.append(pair)
    state = merge({}, refresh, now)
    assert build(summaries, state, now).edges[0].calls_per_min == 500
    later = now + timedelta(seconds=5)
    state = merge(state, batch("shop", later, False, True), later)
    assert build(summaries, state, later).edges[0].calls_per_min == 500


def test_independent_monitor_evaluates_missed_runs_stalls_cost_and_recovery():
    from valxel_estate_mapper.evidence import health_report
    from valxel_estate_mapper.jobs import new_job
    from valxel_estate_mapper.monitor import alerts
    from valxel_estate_mapper.store import InMemoryStore

    store = InMemoryStore()
    job = new_job([])
    job.stage_started_at -= timedelta(hours=2)
    job.counts.input_tokens = 2_000_000
    job.counts.units = 4
    job.counts.valid = 3
    job.counts.needs_review = 1
    store.save_job(job)
    report = health_report(store)
    assert report["jobs"][0]["review_fraction"] == 0.25
    result = alerts(report, ["shop/jaeger"], 1800, 1_000_000, 3600, utcnow(), (4, 12), 5)
    assert {r["reason"] for r in result} == {"missing", "stage_overdue", "token_budget", "estimated_spend"}
    assert not alerts(
        {"jobs": [], "sources": {"shop/jaeger": {"state": "fresh"}}}, ["shop/jaeger"], 1800, 1, 3600, utcnow()
    )


def test_workspace_and_legacy_isolation(tmp_path, mapper_credentials):
    from fastapi.testclient import TestClient

    from valxel_estate_mapper.api import Workspaces, create_app
    from valxel_estate_mapper.extract import StubClient
    from valxel_estate_mapper.jobs import Runner

    headers = mapper_credentials("one", "two")
    client = TestClient(
        create_app(workspaces=Workspaces(tmp_path, lambda store: Runner(store, StubClient())), api_key="k")
    )
    auth = headers("one")
    url = "/v1/estate/runtime"
    assert client.post(url, json=batch("shop", utcnow()).model_dump(mode="json"), headers=auth).status_code == 200
    assert client.get("/v1/estate/health", headers=auth).json()["sources"]
    auth["X-Valxel-Workspace"] = "two"
    assert client.post(url, json=[], headers=auth).status_code == 403
    auth = headers("two")
    assert client.post(url, json=[], headers=auth).status_code == 200
    assert not client.get("/v1/estate/health", headers=auth).json()["sources"]


def test_monitor_reloads_projected_credential(tmp_path, monkeypatch):
    from valxel_estate_mapper.monitor import _headers

    monkeypatch.setenv("VALXEL_WORKSPACE", "one")
    monkeypatch.setenv("VALXEL_ESTATE_MAPPER_API_KEY", "legacy")
    monkeypatch.delenv("VALXEL_ESTATE_MAPPER_TOKEN_FILE", raising=False)
    with pytest.raises(KeyError):
        _headers()
    path = tmp_path / "token"
    monkeypatch.setenv("VALXEL_ESTATE_MAPPER_TOKEN_FILE", str(path))
    for token in ("first", "next"):
        path.write_text(token + "\n")
        assert _headers() == {"Authorization": f"Bearer {token}", "X-Valxel-Workspace": "one"}
