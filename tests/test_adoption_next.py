"""The eval set, the record for every level, run checks, batches, review and audits, owners'
feedback, capabilities, the level report and the planner."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import yaml

from valxel_estate_mapper import catalog, evals, feedback, levels, planning, queries
from valxel_estate_mapper.compose import compose_domains, keep
from valxel_estate_mapper.extract import GatewayClient, MapRequest, MapResponse, StubClient
from valxel_estate_mapper.jobs import Runner, new_job, parser_findings, route_hit, unit_problems
from valxel_estate_mapper.models import (
    Claim,
    Evidence,
    ExtractCapability,
    ExtractEndpoint,
    ExtractStatus,
    FileRef,
    RepoScope,
    Unit,
    UnitExtract,
)
from valxel_estate_mapper.parsers import config_facts, facts_for
from valxel_estate_mapper.planner import cache_key
from valxel_estate_mapper.review import StubReviewer, sampled
from valxel_estate_mapper.store import InMemoryStore

from .conftest import make_repo

CASES = Path(__file__).resolve().parent.parent / "evals" / "cases"
EV = Evidence(path="a", line=1)


def run(store, estate, client=None, **kw):
    job = new_job(
        [RepoScope(repo=str(estate["orders"])), RepoScope(repo=str(estate["platform"]))],
        kw.pop("data_class", "general"),
    )
    return Runner(store, client or StubClient(), workers=2, **kw).run(job)


# --- the eval set -----------------------------------------------------------------------------


def test_stub_baseline_finds_parser_facts_and_no_rules():
    report = evals.run(StubClient(), evals.load_cases(CASES))
    f = report["fields"]
    n = len(list(CASES.glob("*.yaml")))
    assert report["cases"] == n and report["valid"] == n
    # The parser alone finds most routes; the misses are parser work the cases name (evals/README.md).
    assert f["endpoints"]["recall"] >= 0.8 and f["endpoints"]["precision"] >= 0.8
    assert f["decisions"]["recall"] == 0.0 and f["decisions"]["precision"] is None
    assert evals.below(report, 0.8, 0.8) == [
        "outbound_calls recall 0.917 < 0.8"
    ] or "decisions recall 0.0 < 0.8" in evals.below(report, 0.8, 0.8)


class LabelClient:
    """Answers with the labels themselves: a perfect model, to check the scorer."""

    model = "labels"

    def __init__(self, case):
        self.case = case

    def extract(self, req):
        stub = StubClient().extract(req).data
        rules = []
        for label in self.case.expect.get("decisions", []):
            line = evals._line_of(self.case.files, label["file"], label["quote"])
            rules.append(
                {"text": "a rule", "evidence": [{"path": label["file"], "line": line, "quote": label["quote"]}]}
            )
        stub["decisions"] = rules
        return MapResponse(data=stub, model=self.model)


def test_scorer_gives_full_recall_to_the_labels():
    case = next(c for c in evals.load_cases(CASES) if c.id == "java-claims")
    report = evals.run(LabelClient(case), [case])
    assert report["fields"]["decisions"] == {"precision": 1.0, "recall": 1.0, "labels": 3}


def test_a_case_from_a_correction_scores_only_near_its_line():
    code = "a = 1\nif total > LIMIT:\n    reject()\nb = 2\nc = 3\nd = 4\ne = 5\nf = 6\nif other:\n    x()\n"
    case = evals.Case(
        id="fb",
        status="confirmed",
        files={"x.py": code},
        expect={
            "decisions": [{"file": "x.py", "quote": "if total > LIMIT:"}],
            "focus": [{"file": "x.py", "quote": "if total > LIMIT:"}],
        },
    )
    x = UnitExtract(
        decisions=[
            Claim(text="limit", evidence=[Evidence(path="x.py", line=2)]),
            Claim(text="elsewhere", evidence=[Evidence(path="x.py", line=9)]),  # another rule, not scored
        ],
        endpoints=[ExtractEndpoint(method="GET", path="/x", purpose="p", evidence=EV)],
    )
    s = evals.score_extract(case, x)
    assert (s["decisions"].tp, s["decisions"].fp, s["decisions"].fn) == (1, 0, 0)
    assert s["endpoints"].fp == 0


# --- the record for every level ----------------------------------------------------------------


def test_route_auth_schedules_and_access():
    f = facts_for(
        "A.java",
        "java",
        b"""@RestController @RequestMapping("/admin") @PreAuthorize("hasRole('ADMIN')") class A {
  @GetMapping("/users") List<U> users() { return null; }
  @PermitAll @GetMapping("/ping") String ping() { return ""; }
  @Scheduled(cron = "0 0 2 * * *") void lateFees() {}
  @Scheduled(fixedRate = 5000) void poll() {}
}""",
    )
    assert {(r.path, r.auth) for r in f.routes} == {("/admin/users", "roles: ADMIN"), ("/admin/ping", "anonymous")}
    assert [(s.name, s.trigger) for s in f.schedules] == [("lateFees", "cron 0 0 2 * * *"), ("poll", "every 5000 ms")]
    f = facts_for(
        "a.cs",
        "csharp",
        b"""[ApiController][Route("api/x")][Authorize] public class XController : ControllerBase {
  [HttpGet] public IActionResult A() => Ok();
  [Authorize(Roles = "Admin, Ops")][HttpDelete("{id}")] public IActionResult C(int id) => Ok(); }
public class Sync : BackgroundService { protected override Task ExecuteAsync(CancellationToken t) => null; }
class P { void M() { app.MapPost("/secure", () => 1).RequireAuthorization("writers");
  RecurringJob.AddOrUpdate("late-fees", () => Fees.Run(), "0 2 * * *");
  var n = conn.Execute("UPDATE invoices SET fee = 1 WHERE id = @id"); } }""",
    )
    assert {(r.path, r.auth) for r in f.routes} == {
        ("/api/x", "authenticated"),
        ("/api/x/{param}", "roles: Admin, Ops"),
        ("/secure", "policy: writers"),
    }
    assert {(s.name, s.trigger) for s in f.schedules} == {
        ("Sync", "background service"),
        ("late-fees", "cron 0 2 * * *"),
    }
    assert [(e.table, e.access) for e in f.entities] == [("invoices", "write")]
    f = facts_for(
        "jobs.sql",
        "sql",
        b"""BEGIN DBMS_SCHEDULER.CREATE_JOB(job_name => 'LATE_FEES', job_type => 'PLSQL_BLOCK',
  repeat_interval => 'FREQ=DAILY;BYHOUR=2', enabled => TRUE); END;
/
SELECT * FROM orders;
DELETE FROM staging;""",
    )
    assert [(s.name, s.trigger) for s in f.schedules] == [("late_fees", "FREQ=DAILY;BYHOUR=2")]
    assert {(e.table, e.access) for e in f.entities} == {("orders", "read"), ("staging", "write")}
    f = config_facts("ops/crontab", b"0 2 * * * /opt/run-fees.sh\n")
    assert [(s.name, s.trigger) for s in f.schedules] == [("/opt/run-fees.sh", "cron 0 2 * * *")]
    f = config_facts(
        "k8s/cron.yaml",
        b"apiVersion: batch/v1\nkind: CronJob\nmetadata:\n  name: fees\nspec:\n  schedule: '0 2 * * *'\n",
    )
    assert [(s.name, s.trigger) for s in f.schedules] == [("fees", "cron 0 2 * * *")]


def test_flag_and_telemetry_sdks_stay_on_the_component(tmp_path):
    repo = make_repo(
        tmp_path,
        "svc",
        {
            "Dockerfile": "FROM x\n",
            "app.py": "import opentelemetry\nfrom ldclient import get\nimport stripe\n",
        },
    )
    store = InMemoryStore()
    Runner(store, StubClient()).run(new_job([RepoScope(repo=str(repo))]))
    g = store.get_estate()
    s = g.components[0]
    assert s.telemetry == ["opentelemetry"] and s.flags == ["launchdarkly"]
    assert {e.target for e in g.edges} == {"external:sdk:stripe"}  # flags and telemetry aren't systems


def test_tests_that_call_routes_are_recorded(estate):
    subprocess.run(
        [
            "git",
            "-C",
            str(estate["orders"]),
            "rm",
            "-q",
            "orders/src/test/java/com/acme/orders/OrderControllerTest.java",
        ],
        check=True,
    )
    test = estate["orders"] / "orders/src/test/java/com/acme/orders/OrderControllerTest.java"
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text('class T { void t() { mvc.perform(get("/api/orders/42")); } }\n')
    subprocess.run(["git", "-C", str(estate["orders"]), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(estate["orders"]), "commit", "-qm", "test"], check=True)
    store = InMemoryStore()
    run(store, estate)
    orders = next(s for s in store.get_estate().components if s.component == "orders")
    assert orders.tested_routes == ["GET /api/orders/{param}"]
    assert route_hit("/owners/{id}/pets", "/owners/7/pets") and not route_hit("/owners/{id}", "/owners/7/pets")


def test_table_access_is_combined_per_component(estate):
    store = InMemoryStore()
    run(store, estate)
    g = store.get_estate()
    assert g.table_access["orders"] == {"orders/orders": "unknown", "platform/gateway": "read"}


def test_rules_risks_capabilities_and_auth_reach_the_catalog(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    entry = next(
        e for c in catalog.draft(store)["catalogs"].values() for e in c["components"] if e["id"] == "orders/orders"
    )
    assert entry["rules"] and entry["rules"][0]["text"] == "orders over the limit are refused"
    assert [c["name"] for c in entry["capabilities"]] == ["Manage orders", "Manage pricingservice"]
    http = next(i for i in entry["provides"] if i["name"] == "GET /api/orders/{param}")
    assert http["purpose"] == "spring route" and http["auth"] is None and http["tested"] is False


class RulesClient:
    """The stub's record plus one business rule on the controller."""

    model = "rules"

    def extract(self, req):
        data = StubClient().extract(req).data
        for path, code in req.code.items():
            for i, line in enumerate(code.splitlines(), 1):
                if "limit" in line:
                    data["decisions"] = [
                        {
                            "text": "orders over the limit are refused",
                            "evidence": [{"path": path, "line": i, "quote": line.strip()}],
                        }
                    ]
        return MapResponse(data=data, model=self.model)

    def extract_batch(self, reqs):
        return [MapResponse(data=r.data, model=r.model, batch="b1") for r in map(self.extract, reqs)]


# --- run checks ----------------------------------------------------------------------------


def test_unit_invariants_and_parser_findings():
    f = FileRef(path="a.py", blob_sha="x", size=1, language="python")
    units = [
        Unit(repo="r", unit_id="u1", language="python", files=[f], est_tokens=10, cache_key="k1"),
        Unit(repo="r", unit_id="u2", language="python", files=[f, f], est_tokens=99_999, cache_key="k2"),
    ]
    problems = unit_problems(units, 12_000)
    assert any("a.py is in units" in p for p in problems) and any("over the budget" in p for p in problems)
    facts = facts_for("app.py", "python", b"@app.get('/a')\ndef a(): pass\n")
    x = UnitExtract(
        endpoints=[
            ExtractEndpoint(method="GET", path="/a", purpose="", evidence=EV),
            ExtractEndpoint(method="POST", path="/b", purpose="", evidence=EV),
        ]
    )
    assert parser_findings(x, facts) == ["route POST /b"]


def test_job_manifest_lists_every_unit(estate):
    store = InMemoryStore()
    job = run(store, estate)
    m = queries.job_manifest(store, job.job_id)
    assert len(m["units"]) == job.counts.units
    u = next(u for u in m["units"] if "orders" in u["unit"])
    assert u["files"] and u["status"] == "valid" and u["round"] == 1
    assert queries.findings(store) == {"model_found_parser_missed": [], "runtime_only_edges": []}


# --- batches, review, audits ------------------------------------------------------------------


def test_batch_mode_maps_in_rounds_and_records_the_batch(estate):
    store = InMemoryStore()
    job = run(store, estate, RulesClient(), batch=True, batch_min=1)
    assert job.counts.valid == job.counts.units and job.counts.batches == job.counts.units
    assert {r.batch for r in store.extracts_for(job.job_id)} == {"b1"}


class FailFirstBatch(RulesClient):
    """A first attempt leaves out the routes; with the errors in hand, the next one is right."""

    def __init__(self):
        self.live = 0

    def extract(self, req):
        self.live += 1
        return super().extract(req)

    def extract_batch(self, reqs):
        out = [MapResponse(data=r.data, model=r.model, batch="b1") for r in map(super().extract, reqs)]
        for req, r in zip(reqs, out, strict=True):
            if not req.errors:
                r.data = {**r.data, "endpoints": []}
        return out


def test_units_that_fail_a_batch_round_go_again_with_their_errors(estate):
    store = InMemoryStore()
    client = FailFirstBatch()
    job = run(store, estate, client, batch=True, batch_min=1)
    assert job.counts.valid == job.counts.units
    assert {r.round for r in store.extracts_for(job.job_id) if r.facts.routes} == {2}  # fixed by round 2
    assert client.live == 0  # nothing needed a live call


def test_reviewer_rejects_unsupported_rules_and_audits_a_sample(estate):
    store = InMemoryStore()
    job = run(store, estate, UnsupportedRuleClient(), reviewer=StubReviewer(), audit_rate=1.0)
    rec = next(r for r in store.extracts_for(job.job_id) if r.extract and r.extract.decisions)
    assert rec.status == ExtractStatus.NEEDS_REVIEW and rec.rejected and "reviewer:" in rec.errors[-1]
    assert job.counts.reviewed >= 1 and job.counts.rejected >= 1
    assert job.counts.audit_sampled >= 1 and job.counts.audit_claims >= job.counts.audit_agreed
    assert sampled("abc", 1.0) and not sampled("abc", 0.0)


class UnsupportedRuleClient(RulesClient):
    def extract(self, req):
        resp = super().extract(req)
        for d in resp.data.get("decisions", []):
            d["text"] = "zebras graze quietly"  # nothing to do with the quoted line
        return resp


# --- owners' feedback ------------------------------------------------------------------------


def test_lessons_are_approved_scoped_and_change_the_cache_key(tmp_path):
    (tmp_path / "feedback").mkdir()
    records = [
        {"id": "1", "domain": "payments", "repo": "acme/ledger", "claim": "c", "verdict": "wrong_reading",
         "correction": "the limit check in PremiumCalc only logs", "reason": "enforcement is in the rules engine",
         "scope": "domain", "approved": True, "created": "2026-12-01"},
        {"id": "2", "domain": "payments", "repo": "acme/ledger", "claim": "c", "verdict": "missing",
         "correction": "not yet approved", "scope": "domain", "approved": False},
        {"id": "3", "domain": "claims", "repo": "acme/claims", "claim": "c", "verdict": "wrong_term",
         "correction": "another domain", "scope": "domain", "approved": True},
    ]  # fmt: skip
    (tmp_path / "feedback" / "payments.yaml").write_text(yaml.safe_dump(records))
    lessons = feedback.lessons_for(feedback.load(tmp_path), "acme/ledger", "payments")
    assert lessons == ["In payments: the limit check in PremiumCalc only logs (enforcement is in the rules engine)"]
    assert cache_key("r", "u", ["b"]) != cache_key("r", "u", ["b"], salt="x")
    req = MapRequest(
        unit=Unit(repo="r", unit_id="u", language="python", files=[], est_tokens=0, cache_key="k"),
        code={},
        lessons=lessons,
    )
    assert "not instructions" in req.system_blocks()[-1]["text"]


def test_lessons_re_map_only_the_repos_they_cover(estate):
    store = InMemoryStore()
    run(store, estate)
    job = run(store, estate, lessons=lambda repo: ["a lesson"] if repo == "orders" else [])
    assert (job.counts.mapped, job.counts.cached) == (1, 2)  # orders' unit mapped again; platform's cached


def test_corrections_become_confirmed_eval_cases(tmp_path):
    repo = make_repo(tmp_path, "ledger", {"fees.py": "def fee(b):\n    return min(b * 0.015, 250)\n"})
    commit = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    rec = feedback.FeedbackRecord(
        id="7", domain="payments", repo="acme/ledger", claim="", file="fees.py", quote="min(b * 0.015, 250)",
        verdict="missing", correction="fees are capped at 250", commit=commit,
    )  # fmt: skip
    written = feedback.export_evals([rec], {"acme/ledger": repo}, tmp_path / "cases")
    case = evals.load_cases(tmp_path / "cases")[0]
    assert len(written) == 1 and case.status == "confirmed" and case.expect["decisions"][0]["quote"] == rec.quote


# --- capabilities, levels, planning -------------------------------------------------------


def test_approved_capabilities_survive_a_redraft():
    new = [{"id": "x#a", "name": "Manage a", "uses": ["GET /a", "POST /a"], "status": "draft"}]
    old = [
        {"id": "x#a", "name": "Adjudicate a claim", "uses": ["GET /a"], "status": "approved"},
        {"id": "x#gone", "name": "Old", "uses": [], "status": "approved"},
        {"id": "x#mine", "name": "Owner's own", "uses": [], "status": "approved", "source": "owner"},
    ]
    merged = {c["id"]: c for c in catalog._merge_capabilities(new, old)}
    assert merged["x#a"]["name"] == "Adjudicate a claim" and merged["x#a"]["status"] == "changed"
    assert merged["x#gone"]["status"] == "changed" and merged["x#mine"]["status"] == "approved"


class FakeComposer:
    def compose(self, domain, payload):
        ids = [k["id"] for c in payload["components"] for k in c["capabilities"]]
        return [
            {"name": "Checkout", "description": "d", "composed_of": ids[:2]},
            {"name": "Invented", "description": "d", "composed_of": ["nope#x", ids[0]]},
        ]


def test_domain_pass_keeps_only_compositions_the_graph_supports(estate):
    store = InMemoryStore()
    run(store, estate)
    graph = queries.estate_graph(store)
    out = compose_domains(graph, FakeComposer(), overrides={"orders": "shop", "platform": "shop"})
    names = [c["name"] for c in out.get("shop", [])]
    assert "Invented" not in names
    assert keep([{"name": "x", "composed_of": []}], graph, set()) == []


def test_level_report_and_plans(estate, tmp_path):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    over = {"orders": "shop", "platform": "shop"}
    report = levels.level_report(store, overrides=over)["domains"]["shop"]
    orders = next(c for c in report["components"] if c["component"] == "orders/orders")
    assert orders["levels"]["L1"]["record_complete"] and "rules" not in json.dumps(
        orders["levels"]["L2"]["record_missing"]
    )
    assert any("contracts for" in c for c in orders["levels"]["L2"]["controls_missing"])

    drafted = planning.plan(store, "shop", "shop-2027", overrides=over, strategy="bottom-up")
    pkgs = drafted["packages"]
    assert pkgs[0]["walking_skeleton"] and all(p["status"] in ("blocked", "outline") for p in pkgs)
    order = [p["capabilities"][0].split("#")[0] for p in pkgs]
    assert order.index("orders/orders") < order.index("platform/gateway")  # providers before consumers
    root = planning.write_program(drafted, tmp_path / "gov")
    assert (root / "brief.md").exists() and (root / "plan.yaml").exists()
    assert planning.next_packages(tmp_path / "gov", "shop-2027") == []  # nothing released yet
    first = root / "packages" / f"{pkgs[0]['id']}.yaml"
    first.write_text(yaml.safe_dump({**yaml.safe_load(first.read_text()), "status": "released"}))
    assert [p["id"] for p in planning.next_packages(tmp_path / "gov", "shop-2027")] == [pkgs[0]["id"]]

    raised = planning.plan(store, "shop", "shop-l2", path="raise", level="L2", overrides=over)
    assert raised["packages"] and all(p["path"] == "raise" for p in raised["packages"])


# --- the gateway client's batch -------------------------------------------------------------


def test_gateway_client_reads_batch_answers_in_order(monkeypatch):
    msg = SimpleNamespace(content=[SimpleNamespace(type="tool_use", input={"responsibilities": []})], usage=None)
    batches = SimpleNamespace(
        create=lambda requests: SimpleNamespace(id="b9", processing_status="ended"),
        retrieve=lambda i: None,
        cancel=lambda i: None,
        results=lambda i: [
            SimpleNamespace(custom_id="u1", result=SimpleNamespace(type="errored")),
            SimpleNamespace(custom_id="u0", result=SimpleNamespace(type="succeeded", message=msg)),
        ],
    )
    client = GatewayClient.__new__(GatewayClient)
    client.model, client.max_tokens, client.poll_seconds, client.batch_timeout_s = "m", 10, 0, 1
    client._client = SimpleNamespace(messages=SimpleNamespace(batches=batches))
    req = MapRequest(
        unit=Unit(repo="r", unit_id="u", language="python", files=[], est_tokens=0, cache_key="k"), code={}
    )
    out = client.extract_batch([req, req])
    assert out[0].data == {"responsibilities": []} and out[0].batch == "b9"
    assert out[1].data is None and out[1].error == "batch request errored"


def test_capability_proposals_merge_by_name():
    from valxel_estate_mapper.reduce import merge_capabilities

    a = ExtractCapability(name="Place order", description="d", uses=["POST /o"], evidence=[EV])
    b = ExtractCapability(name="place  ORDER", description="d", uses=["GET /o"], evidence=[EV])
    (cap,) = merge_capabilities("r/c", [(a, "m"), (b, "m")])
    assert cap.uses == ["POST /o", "GET /o"] and cap.id == "r/c#place-order" and cap.source == "model"
