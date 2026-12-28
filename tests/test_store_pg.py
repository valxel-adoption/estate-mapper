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

KEY = "test-key"


@pytest.fixture
def pools():
    a, b = open_pool(URL, max_size=6), open_pool(URL, max_size=6)
    yield a, b
    a.close()
    b.close()


def ws() -> str:
    return f"wrkspc-{uuid.uuid4().hex[:8]}"


def _h(workspace: str) -> dict:
    return {"Authorization": f"Bearer {KEY}", "X-Valxel-Workspace": workspace}


def _pod(pool, owner, repo_root):
    workspaces = Workspaces(
        None, lambda st: Runner(st, StubClient()), make_store=lambda w: PostgresStore(pool, w, owner=owner)
    )
    return TestClient(create_app(workspaces=workspaces, api_key=KEY, repo_root=repo_root))


def test_a_job_started_on_one_pod_is_read_on_another_and_stays_in_its_workspace(pools, estate, tmp_path):
    a, b = _pod(pools[0], "pod-a", tmp_path), _pod(pools[1], "pod-b", tmp_path)
    mine, other = ws(), ws()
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
