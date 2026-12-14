"""One graph per estate: batches of repos mapped at different times build up a single graph."""

from __future__ import annotations

import json
import threading
import time

from valxel_estate_mapper import cli, queries
from valxel_estate_mapper.extract import MapRequest, MapResponse, StubClient
from valxel_estate_mapper.jobs import Runner, new_job, repo_name
from valxel_estate_mapper.models import JobStage, RepoScope
from valxel_estate_mapper.store import FileStore, InMemoryStore

from .conftest import make_repo


def map_repos(store, *repos, **kwargs):
    job = new_job([RepoScope(repo=str(r)) for r in repos])
    return Runner(store, kwargs.pop("client", None) or StubClient(), **kwargs).run(job)


def edges(store):
    return {(e.source, e.target, e.kind.value, e.detail) for e in store.get_estate().edges}


def test_a_later_batch_resolves_calls_from_an_earlier_one(estate, tmp_path):
    store = FileStore(tmp_path / "store")
    first = map_repos(store, estate["platform"])
    assert first.stage == JobStage.DONE
    assert edges(store) == set()
    waiting = queries.coverage(store)["unresolved_internal"]
    assert {(c["caller"], c["detail"]) for c in waiting} == {
        ("platform/gateway", "PricingService"),
        ("platform/gateway", "GET http://orders/api/orders/42"),
        ("platform/billing", "POST /api/orders"),
    }

    store = FileStore(tmp_path / "store")  # the second batch runs later, in a new process
    second = map_repos(store, estate["orders"])
    assert second.counts.units == 1  # only the new repo is mapped; platform's snapshot is reused
    assert edges(store) == {
        ("platform/gateway", "orders/orders", "grpc", "PricingService"),
        ("platform/gateway", "orders/orders", "http", "GET http://orders/api/orders/42"),
        ("platform/billing", "orders/orders", "http", "POST /api/orders"),
        ("orders/orders", "platform/billing", "topic", "orders.created"),
    }
    cov = queries.coverage(store)
    assert [r["repo"] for r in cov["repos"]] == ["orders", "platform"]
    assert cov["unresolved_internal"] == [] and cov["edges"] == 4
    assert queries.repo_status(store, "platform")["job_id"] == first.job_id


def test_forgetting_a_repo_takes_its_edges_out(estate):
    store = InMemoryStore()
    runner = Runner(store, StubClient())
    runner.run(new_job([RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))]))
    assert runner.forget("orders") and not runner.forget("orders")
    assert edges(store) == set()
    assert len(queries.coverage(store)["unresolved_internal"]) == 3


def test_one_repo_failing_does_not_hold_back_the_others(estate, tmp_path):
    store = InMemoryStore()
    job = map_repos(store, estate["orders"], tmp_path / "missing")
    assert job.stage == JobStage.FAILED and "missing: ValueError" in job.error
    assert job.repos == {"orders": JobStage.DONE, "missing": JobStage.FAILED}
    assert [s.repo for s in store.snapshots()] == ["orders"]
    assert store.get_estate() is not None


def test_two_repos_with_one_name_are_not_merged(estate, tmp_path):
    store = InMemoryStore()
    map_repos(store, estate["orders"])
    other = make_repo(tmp_path / "elsewhere", "orders", {"svc/app.py": "x = 1\n"})
    job = map_repos(store, other)
    assert job.stage == JobStage.FAILED and "already has a repo named orders" in job.error
    assert store.get_snapshot("orders").source == str(estate["orders"].resolve())


def test_clone_urls_keep_the_owner_in_the_name():
    assert repo_name(RepoScope(repo="https://github.com/acme-payments/api.git")) == "acme-payments/api"
    assert repo_name(RepoScope(repo="https://github.com/acme-cards/api/")) == "acme-cards/api"
    assert repo_name(RepoScope(repo="/srv/repos/orders")) == "orders"


class CountingClient:
    """Records how many calls are in flight at once."""

    model = "fake"

    def __init__(self):
        self.stub = StubClient()
        self.lock = threading.Lock()
        self.now = self.peak = 0

    def extract(self, req: MapRequest) -> MapResponse:
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(0.02)
        with self.lock:
            self.now -= 1
        return MapResponse(data=self.stub.extract(req).data, model=self.model)


def test_repos_run_in_parallel_under_one_cap_on_model_calls(tmp_path):
    repos = [
        make_repo(
            tmp_path,
            f"svc{i}",
            {f"m{j}/Dockerfile": "FROM x\n" for j in range(3)} | {f"m{j}/app.py": "x = 1\n" for j in range(3)},
        )
        for i in range(4)
    ]
    store = InMemoryStore()
    client = CountingClient()
    job = map_repos(store, *repos, client=client, workers=4, repo_workers=4, max_in_flight=3)
    assert job.stage == JobStage.DONE and job.counts.mapped == 12
    assert 1 < client.peak <= 3


def test_coverage_separates_third_party_hosts(tmp_path):
    repo = make_repo(
        tmp_path,
        "pay",
        {
            "svc/Dockerfile": "FROM python:3.12\n",
            "svc/app.py": (
                "import requests\n"
                "def charge():\n"
                '    requests.post("https://api.stripe.com/v1/charges")\n'
                '    requests.get("http://ledger.default.svc.cluster.local/entries")\n'
            ),
        },
    )
    store = InMemoryStore()
    map_repos(store, repo)
    cov = queries.coverage(store)
    assert [(x["id"], x["users"]) for x in cov["external_systems"]] == [("external:http:api.stripe.com", ["pay/svc"])]
    assert [c["detail"] for c in cov["unresolved_internal"]] == ["GET http://ledger.default.svc.cluster.local/entries"]


def test_cli_estate_prints_coverage_and_forgets(estate, tmp_path, capsys):
    store = tmp_path / "store"
    assert cli.main(["estate", "--store", str(store)]) == 1
    capsys.readouterr()
    cli.main(["run", str(estate["platform"]), "--store", str(store)])
    cli.main(["run", str(estate["orders"]), "--store", str(store)])
    out = json.loads(capsys.readouterr().out.split("\n}\n")[-2] + "\n}")
    assert out["repos"] == {"orders": "done"} and len(out["edges"]) == 4
    assert cli.main(["estate", "--store", str(store), "--forget", "orders"]) == 0
    cov = json.loads(capsys.readouterr().out)
    assert [r["repo"] for r in cov["repos"]] == ["platform"] and cov["edges"] == 0
    assert cli.main(["estate", "--store", str(store), "--forget", "orders"]) == 1
