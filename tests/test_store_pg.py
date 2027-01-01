"""The Postgres store (store_pg.py): any pod serves any workspace. Each test plays two pods (two pools,
two owners) on one database; workspaces stay apart, locks hold across pods, and a job whose pod
stopped is failed as interrupted while a live pod's jobs keep running. Needs a database:
VALXEL_ESTATE_MAPPER_TEST_DATABASE_URL (CI's Postgres service)."""

from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
from fastapi.testclient import TestClient

URL = os.environ.get("VALXEL_ESTATE_MAPPER_TEST_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="needs VALXEL_ESTATE_MAPPER_TEST_DATABASE_URL")

if URL:
    from valxel_estate_mapper.api import Workspaces, create_app
    from valxel_estate_mapper.extract import StubClient
    from valxel_estate_mapper.jobs import Runner, new_job
    from valxel_estate_mapper.models import JobStage, RepoScope
    from valxel_estate_mapper.store_pg import INTERRUPTED, PostgresStore, open_pool


@pytest.fixture
def pools():
    a, b = open_pool(URL, max_size=6), open_pool(URL, max_size=6)
    yield a, b
    a.close()
    b.close()


def ws() -> str:
    return f"wrkspc-{uuid.uuid4().hex[:8]}"


def _pod(pool, owner, repo_root):
    workspaces = Workspaces(
        None, lambda st: Runner(st, StubClient()), make_store=lambda w: PostgresStore(pool, w, owner=owner)
    )
    return TestClient(create_app(workspaces=workspaces, repo_root=repo_root))


def test_a_job_started_on_one_pod_is_read_on_another_and_stays_in_its_workspace(
    pools, estate, tmp_path, mapper_credentials, monkeypatch
):
    mine, other = ws(), ws()
    _h = mapper_credentials(mine, other)
    monkeypatch.setenv("VALXEL_ESTATE_MAPPER_TOOL_CLIENT_ID", "tool")
    monkeypatch.delenv("VALXEL_ESTATE_MAPPER_GRANTS_FILE")
    a, b = _pod(pools[0], "pod-a", tmp_path), _pod(pools[1], "pod-b", tmp_path)
    for w in (mine, other):
        approval = dict(
            sub="worker",
            client_id="tool",
            expires=int(time.time()) + 600,
            scopes=["jobs.start", "jobs.read", "estate.read"],
            repos=[str(estate["orders"]), str(estate["platform"])],
        )
        assert a.put(f"/v1/grants/grant-{w}", headers=_h(w, scope="grants.manage"), json=approval).status_code == 204
    body = {
        "scope": [{"repo": str(estate["orders"])}, {"repo": str(estate["platform"])}],
        "credentials": {"github.com/acme": "ghs_secret"},
    }
    job = a.post("/v1/jobs", json=body, headers=_h(mine)).json()
    for _ in range(300):
        seen = b.get(f"/v1/jobs/{job['job_id']}", headers=_h(mine)).json()
        if seen["stage"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert seen["stage"] == "done"
    assert b.get("/v1/estate/levels", headers=_h(mine)).json()["domains"]  # the estate, from the other pod
    assert b.get("/v1/jobs", headers=_h(other)).json() == []
    assert b.get(f"/v1/jobs/{job['job_id']}", headers=_h(other)).status_code == 404
    with pools[0].connection() as conn:  # the token never reaches the database
        rows = conn.execute(
            "SELECT set_config('mapper.workspace', %s, false), (SELECT string_agg(body::text, '') FROM mapper_records)",
            (mine,),
        ).fetchone()
    assert "ghs_secret" not in (rows[1] or "")


def test_row_level_security_shows_a_transaction_only_its_workspace(pools):
    one, two = ws(), ws()
    PostgresStore(pools[0], one).save_job(new_job([RepoScope(repo="https://github.com/acme/a.git")]))
    assert PostgresStore(pools[1], two).list_jobs() == []
    with pools[1].connection() as conn:
        assert conn.execute("SELECT count(*) FROM mapper_records").fetchone()[0] == 0  # no workspace named: nothing
    assert len(PostgresStore(pools[1], one).list_jobs()) == 1


def test_a_job_whose_pod_stopped_is_failed_and_a_live_pods_is_not(pools):
    w = ws()
    dead, live = (
        PostgresStore(pools[0], w, owner="pod-a", lease_s=1),
        PostgresStore(pools[1], w, owner="pod-b", lease_s=1),
    )
    lost, running = (
        new_job([RepoScope(repo="https://github.com/acme/a.git")]),
        new_job([RepoScope(repo="https://github.com/acme/b.git")]),
    )
    lost.stage = running.stage = JobStage.MAP
    dead.save_job(lost)
    with dead._running_lock:  # pod a stops: its heartbeat renews nothing more
        dead._running.clear()
    live.save_job(running)  # pod b keeps renewing
    time.sleep(1.6)
    reader = PostgresStore(pools[1], w, owner="pod-c")
    got = {j.job_id: j for j in reader.list_jobs()}
    assert got[lost.job_id].stage == JobStage.FAILED and got[lost.job_id].error == INTERRUPTED
    assert got[running.job_id].stage == JobStage.MAP
    running.stage = JobStage.DONE
    live.save_job(running)  # a finished job holds no lease
    time.sleep(1.2)
    assert reader.get_job(running.job_id).stage == JobStage.DONE


def test_a_lock_holds_across_pods_and_only_within_a_workspace(pools):
    w, elsewhere = ws(), ws()
    a, b, c = PostgresStore(pools[0], w), PostgresStore(pools[1], w), PostgresStore(pools[1], elsewhere)
    order: list[str] = []
    entered = threading.Event()

    def hold():
        with a.lock("estate"):
            entered.set()
            time.sleep(0.4)
            order.append("a")

    t = threading.Thread(target=hold)
    t.start()
    entered.wait(2)
    with c.lock("estate"):  # another workspace's estate: not blocked
        order.append("c")
    with b.lock("estate"):  # the same estate on another pod: waits for a
        order.append("b")
    t.join()
    assert order == ["c", "a", "b"]


def test_extracts_and_snapshots_round_trip_and_supersede(pools, estate, tmp_path):
    w = ws()
    store = PostgresStore(pools[0], w)
    runner = Runner(store, StubClient())
    job = new_job([RepoScope(repo=str(estate["orders"]))])
    runner.run(job)
    assert store.get_job(job.job_id).stage == JobStage.DONE
    recs = store.extracts_for(job.job_id)
    assert recs and all(store.get_extract(r.cache_key) for r in recs)
    assert [s.repo for s in store.snapshots()] and store.get_estate() is not None
    again = new_job([RepoScope(repo=str(estate["orders"]))])
    runner.run(again)  # nothing changed: every extract comes from the cache
    assert {r.cache_key for r in store.extracts_for(again.job_id)} == {r.cache_key for r in recs}
    repo = store.snapshots()[0].repo
    assert store.delete_snapshot(repo) and store.get_snapshot(repo) is None


def test_read_sweep_accounts_once_and_rejects_late_completion(pools, monkeypatch):
    from valxel_estate_mapper import telemetry
    from valxel_estate_mapper.store import FinishedAttempt

    seen = []
    monkeypatch.setattr(telemetry, "terminal", lambda outcome, seconds: seen.append((outcome, seconds)))
    workspace = ws()
    writer = PostgresStore(pools[0], workspace, owner="gone")
    reader = PostgresStore(pools[1], workspace, owner="reader")
    job = new_job([])
    writer.save_job(job)
    with writer._running_lock:
        writer._running.clear()
    with writer._tx() as c:
        c.execute("UPDATE mapper_records SET lease_until=now()-interval '1 minute' WHERE kind='job'")
    assert reader.get_job(job.job_id).stage == JobStage.FAILED
    assert reader.sweep() == 0
    job.stage = JobStage.DONE
    with pytest.raises(FinishedAttempt):
        writer.save_job(job)
    assert reader.get_job(job.job_id).error == INTERRUPTED
    assert len(seen) == 1 and seen[0][0] == "interrupted" and seen[0][1] >= 0


def test_grants_across_pods(pools, tmp_path, mapper_credentials, monkeypatch):
    from valxel_estate_mapper.access import Access

    mine, other = ws(), ws()
    h = mapper_credentials(mine, other)
    monkeypatch.setenv("VALXEL_ESTATE_MAPPER_TOOL_CLIENT_ID", "tool")
    a, b = _pod(pools[0], "a", tmp_path), _pod(pools[1], "b", tmp_path)
    gid = f"grant-{mine}"
    route = f"/v1/grants/{gid}"
    approval = dict(
        sub="worker",
        client_id="tool",
        expires=int(time.time()) + 600,
        scopes=["jobs.start", "jobs.read"],
        repos=["orders"],
    )
    manage = h(mine, scope="grants.manage")
    # The file fixture grants both workspaces access. Database mode must ignore it.
    assert b.get("/v1/jobs", headers=h(mine)).status_code == 403
    for headers in (
        h(mine),
        h(mine, scope="grants.manage", client_id="publisher"),
        h(mine, scope="grants.manage jobs.read"),
        h(mine, scope="grants.manage", grant_id="different"),
        {**manage, "X-Valxel-Workspace": other},
    ):
        assert a.put(route, headers=headers, json=approval).status_code == 403
        assert a.delete(route, headers=headers).status_code == 403
    for invalid in (dict(workspace=other), dict(scopes=["grants.manage"]), dict(expires=1)):
        assert a.put(route, headers=manage, json={**approval, **invalid}).status_code == 422
    for _ in range(2):
        assert a.put(route, headers=manage, json=approval).status_code == 204
    assert a.put(route, headers=manage, json={**approval, "sub": "another"}).status_code == 409
    assert b.get("/v1/jobs", headers=manage).status_code == 403
    assert b.get("/v1/jobs", headers=h(other, grant_id=gid)).status_code == 403
    assert b.get("/v1/jobs", headers=h(mine)).status_code == 200
    with PostgresStore(pools[1], other)._tx() as conn:
        assert conn.execute("SELECT grant_id FROM mapper_grants WHERE grant_id=%s", (gid,)).fetchone() is None
    other_manager = h(other, grant_id=gid, scope="grants.manage")
    assert a.delete(route, headers=other_manager).status_code == 204
    assert a.put(route, headers=other_manager, json=approval).status_code == 409
    running = Access(b.app.state.workspaces.make_store, gid, mine, "tool", "worker", frozenset({"jobs.start"}))
    running.check({"jobs.start"}, ("orders",))
    for _ in range(2):
        assert a.delete(route, headers=manage).status_code == 204
    with pytest.raises(PermissionError):
        running.check({"jobs.start"}, ("orders",))
    assert b.get("/v1/jobs", headers=h(mine)).status_code == 403
    assert a.put(route, headers=manage, json=approval).status_code == 409
    with PostgresStore(pools[1], mine)._tx() as conn:
        row = conn.execute("SELECT issued_by,withdrawn_by,body FROM mapper_grants WHERE grant_id=%s", (gid,)).fetchone()
        assert row[0] == row[1] == {"sub": "worker", "client_id": "tool"}
        assert row[2] is None

    def unavailable(*args):
        raise OSError("unavailable")

    monkeypatch.setattr(PostgresStore, "get_grant", unavailable)
    assert b.get("/v1/jobs", headers=h(mine)).status_code == 403


def test_withdrawal_on_another_pod_stops_queued_job(pools, tmp_path, mapper_credentials, monkeypatch):
    workspace = ws()
    h = mapper_credentials(workspace)
    monkeypatch.setenv("VALXEL_ESTATE_MAPPER_TOOL_CLIENT_ID", "tool")
    issuer, worker = _pod(pools[0], "issuer", tmp_path), _pod(pools[1], "worker", tmp_path)
    manage = h(workspace, scope="grants.manage")
    route = f"/v1/grants/grant-{workspace}"
    repo = str(tmp_path / "orders")
    approval = dict(sub="worker", client_id="tool", expires=int(time.time()) + 600, scopes=["jobs.start"], repos=[repo])
    assert issuer.put(route, headers=manage, json=approval).status_code == 204
    pending = []
    monkeypatch.setattr(
        "valxel_estate_mapper.api.ThreadPoolExecutor.submit", lambda self, fn, *args: pending.append((fn, args))
    )
    result = worker.post("/v1/jobs", headers=h(workspace, scope="jobs.start"), json={"scope": [{"repo": repo}]})
    assert result.status_code == 202
    assert issuer.delete(route, headers=manage).status_code == 204
    run, args = pending.pop()
    with pytest.raises(PermissionError):
        run(*args)
    stored = PostgresStore(pools[0], workspace).get_job(result.json()["job_id"])
    assert stored.stage == JobStage.FAILED and stored.error == "PermissionError"
