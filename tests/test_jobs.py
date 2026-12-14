from __future__ import annotations

from valxel_estate_mapper.extract import MapRequest, MapResponse, StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import EdgeKind, ExtractStatus, JobStage, RepoScope, RuntimeFact, RuntimeStatus
from valxel_estate_mapper.store import FileStore, InMemoryStore

from .conftest import write


def run(store, estate, client=None, runtime=()):
    job = new_job([RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))])
    return Runner(store, client or StubClient(), workers=2).run(job, runtime)


def edges(store, job):
    g = store.get_estate()
    return {(e.source, e.target, e.kind.value, e.detail) for e in g.edges}


def test_the_estate_joins_across_repos_and_languages(estate):
    store = InMemoryStore()
    job = run(store, estate)
    assert job.stage == JobStage.DONE, job.error
    assert job.counts.units == 3 and job.counts.valid == 3 and job.counts.needs_review == 0
    assert job.counts.files["mapped"] == 5 and job.counts.files["test"] == 1
    assert job.repos == {"orders": JobStage.DONE, "platform": JobStage.DONE}
    assert edges(store, job) == {
        ("platform/gateway", "orders/orders", "grpc", "PricingService"),
        ("platform/gateway", "orders/orders", "http", "GET http://orders/api/orders/42"),
        ("platform/billing", "orders/orders", "http", "POST /api/orders"),
        ("orders/orders", "platform/billing", "topic", "orders.created"),
    }
    g = store.get_estate()
    assert g.shared_tables == {"orders": ["orders/orders", "platform/gateway"]}
    assert g.unresolved_calls == []
    assert {i.repo for i in store.inventories(job.job_id)} == {"orders", "platform"}


def test_a_rerun_only_maps_changed_units(estate, tmp_path):
    store = FileStore(tmp_path / "store")
    first = run(store, estate)
    assert first.counts.mapped == 3
    write(estate["platform"], {"billing/worker.py": "consumer = KafkaConsumer('orders.created')\n"})
    store = FileStore(tmp_path / "store")  # a new process reads the same directory
    second = run(store, estate)
    assert (second.counts.cached, second.counts.mapped) == (2, 1)
    superseded = [r for r in store.extracts.values() if r.status == ExtractStatus.SUPERSEDED]
    assert [r.unit_id for r in superseded] == ["billing#python#1"]
    # billing no longer calls POST /api/orders
    assert ("platform/billing", "orders/orders", "http", "POST /api/orders") not in edges(store, second)


class FlakyClient:
    """Wrong the first time, right after it sees the errors."""

    model = "fake"

    def __init__(self):
        self.stub = StubClient()
        self.seen_errors: list[list[str]] = []

    def extract(self, req: MapRequest) -> MapResponse:
        self.seen_errors.append(list(req.errors))
        resp = self.stub.extract(req)
        if not req.errors:
            resp.data["endpoints"] = []  # leaves out the routes the parser found
        return MapResponse(data=resp.data, model=self.model, input_tokens=100, output_tokens=10)


class BrokenClient:
    model = "fake"

    def extract(self, req: MapRequest) -> MapResponse:
        return MapResponse(data=None, model=self.model, error="model call failed: 529 overloaded")


def test_failed_validation_is_retried_with_the_errors(estate):
    store = InMemoryStore()
    client = FlakyClient()
    job = run(store, estate, client)
    assert job.counts.valid == 3 and job.counts.needs_review == 0
    retried = [e for e in client.seen_errors if e]
    assert retried and any("endpoints missing" in e for errs in retried for e in errs)
    assert job.counts.model_calls >= 4 and job.counts.input_tokens == 100 * job.counts.model_calls


def test_units_that_never_validate_need_review(estate):
    store = InMemoryStore()
    job = run(store, estate, BrokenClient())
    assert job.stage == JobStage.DONE
    assert job.counts.needs_review == 3
    records = store.extracts_for(job.job_id)
    assert all(r.status == ExtractStatus.NEEDS_REVIEW and r.attempts == 3 for r in records)
    assert "529" in records[0].errors[0]
    # parser facts still feed the join, so the graph is there even without a model
    assert ("platform/gateway", "orders/orders", "grpc", "PricingService") in edges(store, job)
    # and a later run retries them instead of trusting them
    again = run(store, estate, StubClient())
    assert again.counts.cached == 0 and again.counts.valid == 3


def test_runtime_evidence_reconciles_edges(estate):
    store = InMemoryStore()
    runtime = [
        RuntimeFact(
            source="platform/gateway",
            target="orders/orders",
            kind=EdgeKind.GRPC,
            detail="PricingService",
            calls_per_min=42.0,
            window="7d",
        ),
        RuntimeFact(
            source="platform/billing", target="platform/gateway", kind=EdgeKind.HTTP, detail="GET /status", window="7d"
        ),
    ]
    run(store, estate, runtime=runtime)
    by = {(e.source, e.target, e.kind): e for e in store.get_estate().edges}
    assert by[("platform/gateway", "orders/orders", EdgeKind.GRPC)].runtime == RuntimeStatus.CONFIRMED
    assert by[("platform/gateway", "orders/orders", EdgeKind.GRPC)].calls_per_min == 42.0
    assert by[("platform/billing", "orders/orders", EdgeKind.HTTP)].runtime == RuntimeStatus.CODE_ONLY
    assert by[("orders/orders", "platform/billing", EdgeKind.TOPIC)].runtime == RuntimeStatus.UNKNOWN
    assert by[("platform/billing", "platform/gateway", EdgeKind.HTTP)].runtime == RuntimeStatus.RUNTIME_ONLY


def test_a_bad_scope_fails_the_job_with_a_reason(tmp_path):
    store = InMemoryStore()
    job = Runner(store, StubClient()).run(new_job([RepoScope(repo=str(tmp_path / "nope"))]))
    assert job.stage == JobStage.FAILED
    assert "not a git repository" in job.error


def test_hosts_match_module_names_by_suffix(tmp_path):
    from .conftest import make_repo

    repo = make_repo(
        tmp_path,
        "clinic",
        {
            "spring-customers-service/pom.xml": "<project/>\n",
            "spring-customers-service/src/main/java/O.java": '@RestController class O { @GetMapping("/owners/{id}") O g(){return null;} }\n',
            "spring-api-gateway/pom.xml": "<project/>\n",
            "spring-api-gateway/src/main/java/G.java": 'class G { X g(){ return rest.getForObject("http://customers-service/owners/1", X.class); } }\n',
        },
    )
    store = InMemoryStore()
    job = Runner(store, StubClient()).run(new_job([RepoScope(repo=str(repo))]))
    assert edges(store, job) == {
        (
            "clinic/spring-api-gateway",
            "clinic/spring-customers-service",
            "http",
            "GET http://customers-service/owners/1",
        )
    }
