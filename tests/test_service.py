from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from valxel_estate_mapper import queries
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.mcp_server import build_server
from valxel_estate_mapper.models import RepoScope
from valxel_estate_mapper.store import InMemoryStore

KEY = "test-key"
AUTH = {"Authorization": f"Bearer {KEY}"}


@pytest.fixture
def mapped(estate):
    store = InMemoryStore()
    job = new_job([RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))])
    Runner(store, StubClient()).run(job)
    return store


def test_queries(mapped):
    hits = queries.find_capability(mapped, "orders POST")
    assert hits[0]["component"] == "orders/orders"
    assert hits[0]["matches"][0]["evidence"]["path"].endswith("OrderController.java")

    consumers = queries.consumers_of(mapped, "PricingService")
    assert consumers["providers"] == ["orders/orders"]
    assert {c["consumer"] for c in consumers["consumers"]} == {"platform/gateway", "platform/billing"}

    impact = queries.impact_of_change(mapped, "orders")
    assert impact["affected_by_level"] == [["platform/billing", "platform/gateway"]]
    assert impact["shared_tables"] == {"orders": ["orders/orders", "platform/gateway"]}

    status = queries.repo_status(mapped, "orders")
    assert status["mapped"] and status["units"] == 1 and status["needs_review"] == 0
    assert status["components"] == ["orders"]
    assert queries.repo_status(mapped, "unknown") == {"repo": "unknown", "mapped": False}
    with pytest.raises(queries.NotFound):
        queries.consumers_of(mapped, "NoSuchService")


def test_caller_commits_belong_to_the_joined_components(mapped):
    snap = mapped.get_snapshot("platform")
    snap.component_commits = {"gateway": "a" * 40}
    snap.commit = "b" * 40
    mapped.put_snapshot(snap)
    graph = Runner(mapped, StubClient()).rejoin()
    snap.component_commits["gateway"] = "c" * 40
    mapped.put_snapshot(snap)

    def commits():
        return {c["consumer"]: c["commit"] for c in queries.consumers_of(mapped, "PricingService")["consumers"]}

    assert commits() == {"platform/gateway": "a" * 40, "platform/billing": "b" * 40}
    for edge in graph.edges:
        edge.evidence = []
    mapped.save_estate(graph)
    assert set(commits().values()) == {None}


def test_pre_revision_graph_does_not_guess_caller_commit(mapped):
    graph = mapped.get_estate()
    mapped.save_estate(type(graph).model_validate(graph.model_dump(exclude={"component_commits"})))
    assert all(c["commit"] is None for c in queries.consumers_of(mapped, "PricingService")["consumers"])


def test_api_runs_jobs_and_answers_queries(estate, tmp_path):
    from valxel_estate_mapper.api import create_app

    store = InMemoryStore()
    app = create_app(store, Runner(store, StubClient()), api_key=KEY, repo_root=tmp_path)
    client = TestClient(app)

    assert client.get("/healthz").status_code == 200
    assert client.get("/v1/jobs").status_code == 401
    assert client.get("/v1/jobs", headers={"Authorization": "Bearer wrong"}).status_code == 401

    body = {"scope": [{"repo": str(estate["orders"])}, {"repo": str(estate["platform"])}]}
    resp = client.post("/v1/jobs", json=body, headers=AUTH)
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]
    for _ in range(100):
        job = client.get(f"/v1/jobs/{job_id}", headers=AUTH).json()
        if job["stage"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert job["stage"] == "done", job

    graph = client.get("/v1/estate/graph", headers=AUTH).json()
    assert len(graph["edges"]) == 4 and graph["built_at"]
    cov = client.get("/v1/estate/coverage", headers=AUTH).json()
    assert [r["repo"] for r in cov["repos"]] == ["orders", "platform"] and cov["unresolved_internal"] == []
    assert client.get(f"/v1/jobs/{job_id}/extracts?status=needs_review", headers=AUTH).json() == []
    assert len(client.get(f"/v1/jobs/{job_id}/inventory", headers=AUTH).json()) == 2
    assert client.get("/v1/query/consumers", params={"of": "orders"}, headers=AUTH).status_code == 200
    assert client.get("/v1/query/consumers", params={"of": "nothing"}, headers=AUTH).status_code == 404
    assert client.get("/v1/query/repos/platform/status", headers=AUTH).json()["mapped"] is True

    draft = client.post(
        "/v1/estate/catalog/draft", json={"overrides": {"orders": "orders", "platform": "platform"}}, headers=AUTH
    ).json()
    assert set(draft["catalogs"]) == {"orders", "platform"}
    mismatch = client.post(
        "/v1/estate/catalog/draft",
        json={"overrides": {"orders": "orders"}, "existing": {"orders": draft["catalogs"]["platform"]}},
        headers=AUTH,
    )
    assert mismatch.status_code == 422
    for invalid in ("invalid", ["plain text"], [{"text": "rule", "tests": "bad"}]):
        gone = {"id": "retired/component", "rules": invalid}
        response = client.post(
            "/v1/estate/catalog/draft",
            json={"existing": {"retired": {"components": [gone]}}},
            headers=AUTH,
        )
        assert response.status_code == 422
        assert "retired/component" in response.json()["detail"]
    ready = client.post("/v1/readiness", json={"repo": "orders", "head": "0" * 40}, headers=AUTH).json()
    assert ready["ready"] is False and ready["checks"][0]["status"] == "fail"
    assert client.get("/v1/query/external", headers=AUTH).json() == {"systems": []}
    assert client.get("/v1/query/external", params={"of": "nope"}, headers=AUTH).status_code == 404
    bad = client.post("/v1/readiness", json={"repo": "orders", "components": ["nope"]}, headers=AUTH)
    assert bad.status_code == 404

    fact = {
        "source": "platform/gateway",
        "target": "orders/orders",
        "kind": "grpc",
        "detail": "PricingService",
        "window": "1d",
    }
    assert client.post("/v1/estate/runtime", json=[fact], headers=AUTH).json() == {"facts": 1, "edges": 4}
    graph = client.get("/v1/estate/graph", headers=AUTH).json()
    assert {e["runtime"] for e in graph["edges"] if e["kind"] == "grpc"} == {"confirmed"}

    assert client.delete("/v1/estate/repos/orders", headers=AUTH).status_code == 204
    assert client.delete("/v1/estate/repos/orders", headers=AUTH).status_code == 404
    assert client.get("/v1/estate/graph", headers=AUTH).json()["edges"] == []
    assert client.get("/v1/query/repos/orders/status", headers=AUTH).json()["mapped"] is False


def test_estate_routes_before_anything_is_mapped(tmp_path):
    from valxel_estate_mapper.api import create_app

    store = InMemoryStore()
    client = TestClient(create_app(store, Runner(store, StubClient()), api_key=KEY, repo_root=tmp_path))
    assert client.get("/v1/estate/graph", headers=AUTH).status_code == 404
    assert client.get("/v1/estate/coverage", headers=AUTH).status_code == 404
    assert client.get("/v1/query/repos/acme/orders/status", headers=AUTH).json() == {
        "repo": "acme/orders",
        "mapped": False,
    }


def test_api_refuses_repos_outside_the_root(estate, tmp_path):
    from valxel_estate_mapper.api import create_app

    store = InMemoryStore()
    app = create_app(store, Runner(store, StubClient()), api_key=KEY, repo_root=tmp_path / "elsewhere")
    resp = TestClient(app).post("/v1/jobs", json={"scope": [{"repo": str(estate["orders"])}]}, headers=AUTH)
    assert resp.status_code == 400 and "outside" in resp.json()["detail"]


def test_api_without_a_key_refuses_everything(tmp_path, monkeypatch):
    from valxel_estate_mapper.api import create_app

    monkeypatch.delenv("VALXEL_ESTATE_MAPPER_API_KEY", raising=False)
    store = InMemoryStore()
    app = create_app(store, Runner(store, StubClient()), repo_root=tmp_path)
    assert TestClient(app).get("/v1/jobs", headers=AUTH).status_code == 503


def test_mcp_tools_are_read_only_and_answer(mapped):
    server = build_server(mapped)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    assert set(tools) == {
        "find_capability",
        "consumers_of",
        "impact_of_change",
        "estate_coverage",
        "external_systems",
        "readiness_check",
        "repo_status",
        "list_capabilities",
        "level_report",
        "plan",
        "next_packages",
        "package",
    }
    assert all(t.annotations and t.annotations.read_only_hint for t in tools.values())
    result = asyncio.run(server.call_tool("consumers_of", {"target": "orders.created"}))
    payload = json.loads(result.content[0].text)
    assert payload["providers"] == ["orders/orders"]
    result = asyncio.run(server.call_tool("estate_coverage", {}))
    assert [r["repo"] for r in json.loads(result.content[0].text)["repos"]] == ["orders", "platform"]
