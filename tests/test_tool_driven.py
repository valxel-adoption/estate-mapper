"""Estate Mapper as the Valxel tool drives it: one store per workspace, a read-only token per job that is
never stored or shown, domain map entries in the shape the tool reads, and plans as drafts."""

from __future__ import annotations

import base64
import json
import time

import pytest
from fastapi.testclient import TestClient

from valxel_estate_mapper import gitutil
from valxel_estate_mapper.api import Workspaces, create_app
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job, token_for
from valxel_estate_mapper.models import RepoScope
from valxel_estate_mapper.store import InMemoryStore

from .conftest import provision
from .conftest import signed_headers as _h


@pytest.fixture(autouse=True)
def grants(monkeypatch, tmp_path):
    return provision(monkeypatch, tmp_path, ("wrkspc-acme", "wrkspc-other"))


def _client(tmp_path, repo_root):
    ws = Workspaces(tmp_path / "stores", lambda st: Runner(st, StubClient()))
    return TestClient(create_app(workspaces=ws, api_key="legacy", repo_root=repo_root))


def _wait(client, workspace, job_id):
    for _ in range(300):
        j = client.get(f"/v1/jobs/{job_id}", headers=_h(workspace)).json()
        if j["stage"] in ("done", "failed"):
            return j
        time.sleep(0.05)
    raise AssertionError("job didn't finish")


def test_each_workspace_has_its_own_estate(estate, tmp_path):
    c = _client(tmp_path, tmp_path)
    body = {
        "scope": [{"repo": str(estate["orders"])}, {"repo": str(estate["platform"])}],
        "credentials": {"github.com/acme": "ghs_secret"},
    }
    job = c.post("/v1/jobs", json=body, headers=_h("wrkspc-acme")).json()
    assert "credentials" not in job and "ghs_secret" not in str(job)
    assert _wait(c, "wrkspc-acme", job["job_id"])["stage"] == "done"
    assert c.get("/v1/estate/levels", headers=_h("wrkspc-acme")).json()["domains"]
    # Another workspace sees none of it.
    assert c.get("/v1/jobs", headers=_h("wrkspc-other")).json() == []
    assert c.get(f"/v1/jobs/{job['job_id']}", headers=_h("wrkspc-other")).status_code == 404
    assert c.get("/v1/estate/graph", headers=_h("wrkspc-other")).status_code == 404
    stored = tmp_path / "stores" / "wrkspc-acme"
    assert stored.is_dir() and not any(
        "ghs_secret" in p.read_text(errors="ignore") for p in stored.rglob("*") if p.is_file()
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"iss": "https://other.example"},
        {"aud": "urn:valxel:estate-mapper:prod"},
        {"aud": ["urn:valxel:estate-mapper:test", "other"]},
        {"exp": 1},
        {"exp": None},
        {"exp": int(time.time()) + 5000},
        {"iat": "now"},
        {"client_id": ""},
        {"sub": None},
        {"workspace": "../escape"},
        {"workspace": "Upper"},
    ],
)
def test_token_contract(tmp_path, changes):
    c = _client(tmp_path, tmp_path)
    assert c.get("/v1/jobs", headers=_h(**changes)).status_code == 401
    assert not c.app.state.workspaces._open


def test_workspace_and_client_bound_before_open(tmp_path):
    c = _client(tmp_path, tmp_path)
    assert c.get("/healthz").status_code == 200
    for headers in ({}, {"Authorization": "Bearer legacy"}, {"Authorization": _h()["Authorization"] + "invalid"}):
        assert c.get("/v1/jobs", headers=headers).status_code == 401
    for headers in (
        _h(client_id="other"),
        _h(sub="other"),
        _h(grant_id="grant-wrkspc-other"),
        {**_h(), "X-Valxel-Workspace": "wrkspc-other"},
    ):
        for route in ("jobs", "jobs/id/inventory", "estate/graph"):
            assert c.get("/v1/" + route, headers=headers).status_code == 403
        assert c.delete("/v1/estate/repos/name", headers=headers).status_code == 403
    assert not c.app.state.workspaces._open
    assert c.get("/v1/jobs", headers={"Authorization": _h()["Authorization"]}).status_code == 200
    assert list(c.app.state.workspaces._open) == ["wrkspc-acme"]


def test_operation_and_job_limits(tmp_path):
    c = _client(tmp_path, tmp_path)
    read = _h(scope="jobs.read")
    assert c.get("/v1/jobs", headers=read).status_code == 200
    assert c.get("/v1/estate/graph", headers=read).status_code == 403
    assert c.post("/v1/estate/runtime", headers=read, json=[]).status_code == 403
    assert c.delete("/v1/estate/repos/x", headers=read).status_code == 403
    body = {"scope": [{"repo": str(tmp_path / "unapproved")}]}
    assert c.post("/v1/jobs", headers=read, json=body).status_code == 403
    assert c.post("/v1/jobs", headers=_h(), json=body).status_code == 403
    limited = _h(scope="jobs.read", job_id="one")
    assert c.get("/v1/jobs/two", headers=limited).status_code == 403
    assert c.get("/v1/jobs", headers=limited).status_code == 403
    assert c.get("/v1/jobs", headers=read).json() == []


def test_grant_changes_restrict_existing_token(tmp_path, grants):
    c = _client(tmp_path, tmp_path)
    headers = _h()
    config = json.loads(grants.read_text())
    entry = config["grant-wrkspc-acme"]
    assert c.get("/v1/jobs", headers=headers).status_code == 200
    entry["scopes"] = ["jobs.read"]
    grants.write_text(json.dumps(config))
    assert c.delete("/v1/estate/repos/x", headers=headers).status_code == 403
    entry["expires"] = 1
    grants.write_text(json.dumps(config))
    assert c.get("/v1/jobs", headers=headers).status_code == 403
    grants.unlink()
    assert c.get("/v1/jobs", headers=headers).status_code == 403


def test_withdrawal_between_dispatch_and_execution(tmp_path, grants, monkeypatch):
    c = _client(tmp_path, tmp_path)
    pending = []
    monkeypatch.setattr(
        "valxel_estate_mapper.api.ThreadPoolExecutor.submit", lambda self, fn, *args: pending.append((fn, args))
    )
    body = {"scope": [{"repo": str(tmp_path / "orders")}]}
    result = c.post("/v1/jobs", headers=_h(scope="jobs.start"), json=body)
    assert result.status_code == 202
    grants.write_text("{}")
    run, args = pending.pop()
    with pytest.raises(PermissionError):
        run(*args)
    stored = c.app.state.workspaces.get("wrkspc-acme").store.get_job(result.json()["job_id"])
    assert stored.stage == "failed"


def test_the_token_for_a_repo_is_its_orgs():
    creds = {"github.com/acme-orders": "t1", "github.com/acme-pay": "t2"}
    assert token_for("https://github.com/acme-orders/orders.git", creds) == "t1"
    assert token_for("https://github.com/acme-other/x", creds) is None
    assert token_for("https://github.com/acme-orders", creds) is None  # no repo: not a repo URL


def test_a_token_reaches_git_through_its_environment_only(monkeypatch, tmp_path):
    seen = []

    class Proc:
        returncode = 128
        stderr = b"fatal: could not read from https://x-access-token:ghs_secret@github.com/acme/orders"

    def run(args, **kw):
        seen.append((args, kw.get("env") or {}))
        return Proc()

    monkeypatch.setattr(gitutil.subprocess, "run", run)
    with pytest.raises(gitutil.GitError) as err:
        gitutil.clone("https://github.com/acme/orders.git", tmp_path / "d", token="ghs_secret")
    args, env = seen[0]
    assert not any("ghs_secret" in a for a in args)
    header = env["GIT_CONFIG_VALUE_0"]
    assert env["GIT_CONFIG_KEY_0"] == "http.extraHeader" and env["GIT_TERMINAL_PROMPT"] == "0"
    assert base64.b64decode(header.removeprefix("Authorization: Basic ")).decode() == "x-access-token:ghs_secret"
    assert "ghs_secret" not in str(err.value) and "***" in str(err.value)
    seen.clear()
    with pytest.raises(gitutil.GitError):
        gitutil.clone("https://github.com/acme/orders.git", tmp_path / "e")
    assert seen[0][1] == {}  # no token: git's own environment, nothing added


def test_map_entries_carry_org_level_and_what_the_record_supports(estate):
    from valxel_estate_mapper import catalog

    store = InMemoryStore()
    Runner(store, StubClient()).run(
        new_job([RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))])
    )
    from valxel_estate_mapper.levels import level_report

    d = catalog.draft(store)["domains"]
    report = level_report(store)["domains"]
    for did, entry in d.items():
        assert "organization" not in entry and "org" in entry and entry["level"] == "L0"
        assert entry["record_supports"] == (report.get(did) or {}).get("record_supports")


def test_the_plan_endpoint_drafts_a_domains_packages(estate, tmp_path):
    c = _client(tmp_path, tmp_path)
    job = c.post(
        "/v1/jobs",
        json={"scope": [{"repo": str(estate["orders"])}, {"repo": str(estate["platform"])}]},
        headers=_h("wrkspc-acme"),
    ).json()
    _wait(c, "wrkspc-acme", job["job_id"])
    headers = _h("wrkspc-acme")
    domains = c.post("/v1/estate/catalog/draft", headers=headers, json={}).json()["domains"]
    components = {item: "shop" for d in domains.values() for item in d["components"]}
    request = {"domain": "shop", "program": "shop-2027", "revision": "rev1", "components": components}
    endpoint = "/v1/estate/plan"
    result = c.post(endpoint, headers=headers, json=request)
    assert result.status_code == 200, result.text
    assert result.json()["brief"]["mapping_revision"] == "rev1"
    assert result.json()["packages"][0]["status"] == "blocked"
    assert c.post(endpoint, headers=_h("wrkspc-other"), json=request).status_code == 404
    assert result.json()["packages"][0]["source_commits"]
    # Move one component of a split repo. Both redrafting and planning use the exact same owners.
    first = result.json()["packages"][0]["scope"]["components"][0]
    components[first] = "moved"
    remap = c.post(
        "/v1/estate/catalog/draft", headers=headers, json={"prefix": "acme-", "overrides": components}
    ).json()
    assert remap["domains"]["moved"]["components"] == [first]
    for name in ("shop", "moved"):
        response = c.post(endpoint, headers=headers, json={**request, "domain": name})
        assert response.status_code == 200, response.text
        for package in response.json()["packages"]:
            assert all(components[item] == name for item in package.get("source_commits", {}))
    components.pop(next(iter(components)))
    assert c.post(endpoint, headers=headers, json=request).status_code == 404
    components["unknown/component"] = "shop"
    assert c.post(endpoint, headers=headers, json=request).status_code == 404
    domain = next(iter(c.get("/v1/estate/levels", headers=_h("wrkspc-acme")).json()["domains"]))
    r = c.get("/v1/estate/plan", params={"domain": domain, "program": "orders-2027"}, headers=_h("wrkspc-acme"))
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["brief"]["program"] == "orders-2027" and isinstance(plan["packages"], list)
    assert (
        c.get("/v1/estate/plan", params={"domain": domain, "program": "Bad Id"}, headers=_h("wrkspc-acme")).status_code
        == 422
    )


def test_a_job_left_mid_run_is_failed_when_the_mapper_starts_again(tmp_path):
    from valxel_estate_mapper.jobs import fail_interrupted
    from valxel_estate_mapper.models import JobStage
    from valxel_estate_mapper.store import FileStore

    store = FileStore(tmp_path / "wrkspc-a")
    running, done = (
        new_job([RepoScope(repo="https://github.com/acme/a.git")]),
        new_job([RepoScope(repo="https://github.com/acme/b.git")]),
    )
    running.stage, done.stage = JobStage.MAP, JobStage.DONE
    store.save_job(running)
    store.save_job(done)
    ws = Workspaces(tmp_path, lambda s: Runner(s, StubClient()))
    ws.get("wrkspc-a")  # opening the workspace's store after a restart
    again = FileStore(tmp_path / "wrkspc-a")
    assert again.get_job(running.job_id).stage == JobStage.FAILED
    assert "interrupted" in again.get_job(running.job_id).error
    assert again.get_job(done.job_id).stage == JobStage.DONE
    assert fail_interrupted(again) == 0


@pytest.mark.parametrize("batch", [True, False])
def test_approval_withdrawal_blocks_next_attempt(tmp_path, grants, monkeypatch, batch):
    from types import SimpleNamespace

    from valxel_estate_mapper.extract import MapResponse
    from valxel_estate_mapper.jobs import _Work

    client = StubClient()
    calls = []

    def withdraw(req):
        calls.append(req)
        grants.write_text("{}")
        return MapResponse(None, "stub", error="try again")

    monkeypatch.setattr(client, "extract", withdraw)
    monkeypatch.setattr(client, "extract_batch", lambda reqs: [withdraw(r) for r in reqs])
    c = _client(tmp_path, tmp_path)
    pending = []
    with monkeypatch.context() as patch:
        patch.setattr(
            "valxel_estate_mapper.api.ThreadPoolExecutor.submit", lambda self, fn, *args: pending.append(fn.__self__)
        )
        body = {"scope": [{"repo": str(tmp_path / "orders")}]}
        assert c.post("/v1/jobs", headers=_h(scope="jobs.start"), json=body).status_code == 202
    runner = pending.pop()
    runner.batch, runner.batch_min, runner.retries, runner.client = batch, 1, 3, client
    with pytest.raises(PermissionError):
        runner._map([_Work(unit=None, req=SimpleNamespace(), model="stub")])
    assert len(calls) == 1
    assert c.post("/v1/estate/runtime", headers=_h(scope="runtime.publish"), json=[]).status_code == 403


def test_delete_uses_snapshot_source(tmp_path, grants):
    from valxel_estate_mapper.models import RepoSnapshot

    c = _client(tmp_path, tmp_path)
    store = c.app.state.workspaces.get("wrkspc-acme").store
    source = "https://github.com/acme/orders"
    store.put_snapshot(RepoSnapshot(repo="acme/orders", source=source, commit="abc", job_id="one"))
    path = "/v1/estate/repos/acme/orders"
    assert c.delete(path, headers=_h()).status_code == 403
    assert store.get_snapshot("acme/orders")
    config = json.loads(grants.read_text())
    config["grant-wrkspc-acme"]["repos"] = [source + ".git"]
    grants.write_text(json.dumps(config))
    assert c.delete(path, headers=_h()).status_code == 204


def test_recheck_before_runtime_save(monkeypatch):
    from contextlib import contextmanager

    store = InMemoryStore()
    granted = True

    @contextmanager
    def lock(name):
        nonlocal granted
        granted = False
        yield

    def check():
        if not granted:
            raise PermissionError

    monkeypatch.setattr(store, "lock", lock)
    monkeypatch.setattr(store, "add_runtime", lambda facts: pytest.fail("saved after withdrawal"))
    with pytest.raises(PermissionError):
        Runner(store, StubClient()).guarded(check).rejoin([object()])


def test_clock_leeway(tmp_path):
    c = _client(tmp_path, tmp_path)
    now = int(time.time())
    for offset, expected in ((5, 200), (60, 401), (-125, 200), (-180, 401)):
        assert c.get("/v1/jobs", headers=_h(iat=now + offset, exp=now + offset + 120)).status_code == expected
