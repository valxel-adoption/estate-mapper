"""Catalog drafting and the readiness check for feature work on legacy code."""

from __future__ import annotations

import json

import yaml

from valxel_estate_mapper import catalog, cli
from valxel_estate_mapper.evidence import Refresh
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import EdgeKind, Observation, RepoScope, RuntimeFact, RuntimeStatus, utcnow
from valxel_estate_mapper.readiness import readiness
from valxel_estate_mapper.store import InMemoryStore

from .conftest import write

DOMAINS = {"orders": "orders", "platform": "platform"}
OPENAPI = """openapi: 3.0.0
paths:
  /api/orders:
    post: {}
  /api/orders/{id}:
    get: {}
"""


def mapped(estate):
    store = InMemoryStore()
    runner = Runner(store, StubClient())
    runner.run(new_job([RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))]))
    return store, runner


def by_status(report):
    return {c["check"]: c["status"] for c in report["checks"]}


def runtime_by_service_name():
    """As the observability server reports them: service names, not repo/component."""
    return [
        RuntimeFact(source="gateway", target="orders", kind=EdgeKind.GRPC, detail="PricingService", window="7d"),
        RuntimeFact(source="gateway", target="orders", kind=EdgeKind.HTTP, detail="GET /api/orders/{id}", window="7d"),
        RuntimeFact(source="billing", target="orders", kind=EdgeKind.HTTP, detail="POST /api/orders", window="7d"),
        RuntimeFact(source="orders", target="billing", kind=EdgeKind.TOPIC, detail="orders.created", window="7d"),
        RuntimeFact(source="gateway", target="unknown-svc", kind=EdgeKind.HTTP, detail="GET /x", window="7d"),
    ]


def test_runtime_facts_by_service_name_resolve_to_components(estate):
    store, runner = mapped(estate)
    graph = runner.rejoin(runtime_by_service_name())
    assert {e.runtime for e in graph.edges} == {RuntimeStatus.CONFIRMED}
    assert len(graph.edges) == 4  # the fact about an unknown service waits; it adds no edge


def test_domains_come_from_organizations():
    assert catalog.domain_of("acme-payments/ledger", "acme-") == "payments"
    assert catalog.domain_of("payments-core/ledger") == "payments-core"
    assert catalog.domain_of("orders") == "unassigned"
    assert catalog.domain_of("orders", overrides={"orders": "sales"}) == "sales"


def test_draft_catalog_from_the_estate_graph(estate):
    store, _ = mapped(estate)
    result = catalog.draft(store, overrides=DOMAINS)
    assert result["domains"]["platform"]["depends_on"] == {"orders": 4}
    assert result["domains"]["orders"]["used_by"] == {"platform": 4}
    assert result["domains"]["orders"]["components"] == ["orders/orders"]

    entry = result["catalogs"]["orders"]["components"][0]
    assert entry["status"] == "draft" and entry["owners"] == ["@acme/orders-team", "@alice"]
    assert entry["summary"] is None and entry["data_class"] is None
    provides = {(i["kind"], i["name"]): i for i in entry["provides"]}
    assert provides[("http", "GET /api/orders/{param}")]["consumers"] == ["platform/gateway"]
    assert provides[("http", "GET /api/orders/{param}")]["visibility"] == "public"
    assert provides[("http", "POST /api/orders")]["declared"] is False
    assert provides[("grpc", "PricingService")]["declared"] is True  # proto/pricing.proto
    assert provides[("topic", "orders.created")]["consumers"] == ["platform/billing"]
    assert entry["tables"] == [{"name": "orders", "shared_with": ["platform/gateway"]}]

    gateway = next(e for e in result["catalogs"]["platform"]["components"] if e["id"] == "platform/gateway")
    assert {(c["kind"], c["provider"]) for c in gateway["consumes"]} == {
        ("grpc", "orders/orders"),
        ("http", "orders/orders"),
    }


def test_a_redraft_keeps_owners_work_and_flags_changes(estate):
    store, runner = mapped(estate)
    first = catalog.draft(store, overrides=DOMAINS)["catalogs"]
    orders = first["orders"]
    orders["components"][0].update(status="approved", approved_by="@alice", summary="Takes orders", data_class="pii")
    orders["components"].append({"id": "orders/retired", "status": "approved"})

    again = catalog.draft(store, overrides=DOMAINS, existing={"orders": orders})["catalogs"]["orders"]
    entry, retired = again["components"]
    assert (entry["status"], entry["summary"], entry["data_class"]) == ("approved", "Takes orders", "pii")
    assert "changes" not in entry
    assert retired["status"] == "removed"

    write(
        estate["orders"],
        {
            "orders/src/main/java/com/acme/orders/Refunds.java": '@RestController class Refunds { @PostMapping("/api/refunds") R r(){return null;} }\n'
        },
    )
    runner.run(new_job([RepoScope(repo=str(estate["orders"]))]))
    changed = catalog.draft(store, overrides=DOMAINS, existing={"orders": orders})["catalogs"]["orders"]
    entry = changed["components"][0]
    assert entry["status"] == "changed" and entry["approved_by"] == "@alice"
    assert entry["changes"] == ["+ provides http POST /api/refunds"]
    assert changed["summary"] == {"changed": 1, "removed": 1}


def test_readiness_before_and_after_raising_the_repo(estate):
    store, runner = mapped(estate)
    report = readiness(store, "orders")
    assert report["ready"] is False
    assert by_status(report) == {
        "mapped_and_fresh": "pass",
        "catalogued": "needs_input",
        "edges_seen_at_runtime": "fail",
        "safety_net": "fail",
        "deployment_adapter": "needs_input",
        "external_systems": "pass",
    }
    safety = next(c for c in report["checks"] if c["check"] == "safety_net")
    assert "orders: GET /api/orders/{param} is used by others but has no OpenAPI contract" in safety["items"]
    assert len(report["first_tasks"]) == 4

    # Raise it: a contract, runtime facts, an approved catalog entry, an adapter.
    write(estate["orders"], {"orders/openapi.yaml": OPENAPI})
    runner.run(new_job([RepoScope(repo=str(estate["orders"]))]))
    runner.rejoin(runtime_by_service_name())
    entries = catalog.draft(store, overrides=DOMAINS)["catalogs"]["orders"]["components"]
    stale = readiness(store, "orders", catalog=entries, head="0" * 40)
    assert by_status(stale)["mapped_and_fresh"] == "fail"
    assert by_status(stale)["catalogued"] == "fail"  # drafts aren't approved

    entries[0]["status"] = "approved"
    adapter = {"name": "jenkins-orders", "capabilities": {"automated_rollback": True}}
    report = readiness(store, "orders", catalog=entries, adapter=adapter)
    assert report["ready"] is False
    assert by_status(report)["edges_seen_at_runtime"] == "fail"  # legacy list has no observation clock
    now = utcnow()
    source = Observation(
        source="jaeger", window="7d", observed_at=now, fetched_at=now, complete=True, facts=runtime_by_service_name()
    )
    runner.rejoin(refresh=Refresh(version=2, domain="orders", sources=[source]))
    report = readiness(store, "orders", catalog=entries, adapter=adapter)
    assert report["ready"] is True, report
    assert by_status(report) == {
        "mapped_and_fresh": "pass",
        "catalogued": "pass",
        "edges_seen_at_runtime": "pass",
        "safety_net": "warn",
        "deployment_adapter": "warn",
        "external_systems": "pass",
    }
    fallbacks = next(c for c in report["checks"] if c["check"] == "deployment_adapter")["items"]
    assert [f.split(":")[0] for f in fallbacks] == ["change_set_envs", "flags", "cohort_metrics"]


def test_readiness_for_unknown_repos_and_components(estate):
    store, _ = mapped(estate)
    assert readiness(store, "nope")["first_tasks"] == ["run Estate Mapper on nope"]
    report = readiness(store, "platform", components=["platform/billing"])
    assert report["components"] == ["platform/billing"]
    import pytest

    from valxel_estate_mapper.queries import NotFound

    with pytest.raises(NotFound, match="has no component ledger"):
        readiness(store, "platform", components=["ledger"])


def test_cli_drafts_catalogs_and_checks_readiness(estate, tmp_path, capsys):
    store = tmp_path / "store"
    cli.main(["run", str(estate["orders"]), str(estate["platform"]), "--store", str(store)])
    capsys.readouterr()
    overrides = tmp_path / "overrides.yaml"
    overrides.write_text(yaml.safe_dump(DOMAINS))
    out = tmp_path / "drafts"
    assert cli.main(["catalog", "--store", str(store), "--out", str(out), "--overrides", str(overrides)]) == 0
    assert json.loads(capsys.readouterr().out) == {"orders": {"draft": 1}, "platform": {"draft": 2}}
    cat = yaml.safe_load((out / "catalogs" / "orders.yaml").read_text())
    assert cat["components"][0]["id"] == "orders/orders"
    assert yaml.safe_load((out / "domains" / "platform.yaml").read_text())["depends_on"] == {"orders": 4}

    cat["components"][0]["status"] = "approved"
    (out / "catalogs" / "orders.yaml").write_text(yaml.safe_dump(cat))
    code = cli.main(["ready", "orders", "--store", str(store), "--catalog", str(out / "catalogs" / "orders.yaml")])
    report = json.loads(capsys.readouterr().out)
    assert code == 3 and by_status(report)["catalogued"] == "pass"
    assert cli.main(["ready", "orders", "--store", str(store), "--component", "ledger"]) == 1
    assert "has no component ledger" in capsys.readouterr().err


def test_an_unused_method_on_a_used_path_is_not_flagged(estate):
    write(
        estate["orders"],
        {
            "orders/src/main/java/com/acme/orders/Admin.java": '@RestController class Admin { @PutMapping("/api/orders/{id}") O u(){return null;} }\n'
        },
    )
    store, _ = mapped(estate)
    items = next(c for c in readiness(store, "orders")["checks"] if c["check"] == "safety_net")["items"]
    assert any("GET /api/orders/{param} is used" in i for i in items)
    assert not any("PUT /api/orders/{param}" in i for i in items)
    entry = catalog.draft(store, overrides=DOMAINS)["catalogs"]["orders"]["components"][0]
    put = next(i for i in entry["provides"] if i["name"] == "PUT /api/orders/{param}")
    assert put["visibility"] == "no_known_consumer"
