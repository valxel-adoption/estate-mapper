"""Estate Mapper as the Valxel tool drives it: one store per workspace, a read-only token per job that is
never stored or shown, domain map entries in the shape the tool reads, and plans as drafts."""

from __future__ import annotations

import base64
import time

import pytest
from fastapi.testclient import TestClient

from valxel_estate_mapper import gitutil
from valxel_estate_mapper.api import Workspaces, create_app
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job, token_for
from valxel_estate_mapper.models import RepoScope
from valxel_estate_mapper.store import InMemoryStore

KEY = "test-key"


def _client(tmp_path, repo_root):
    ws = Workspaces(tmp_path / "stores", lambda st: Runner(st, StubClient()))
    return TestClient(create_app(workspaces=ws, api_key=KEY, repo_root=repo_root))


def _h(workspace: str) -> dict:
    return {"Authorization": f"Bearer {KEY}", "X-Valxel-Workspace": workspace}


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


def test_a_request_must_name_a_well_formed_workspace(tmp_path):
    c = _client(tmp_path, tmp_path)
    assert c.get("/v1/jobs", headers={"Authorization": f"Bearer {KEY}"}).status_code == 400
    assert c.get("/v1/jobs", headers=_h("../escape")).status_code == 400
    assert c.get("/v1/jobs", headers=_h("Upper")).status_code == 400
    assert c.get("/v1/jobs", headers={"X-Valxel-Workspace": "w"}).status_code == 401  # the key still comes first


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
