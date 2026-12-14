"""The level report: for each component and domain, which conformance levels the mapped record
supports, and which controls the level demands that the code doesn't have yet.

The record (what Estate Mapper knows) is complete for a level when every fact that level's work rests on
has been mapped. Controls (tests above the floor, a flag client, a deploy adapter) are not
mapped; agents build them when a domain climbs, and the report names the missing ones so they
become the first pull requests. A domain's level is the lowest of its components', as in the target
state.

| Level | The tool may | The record adds |
| --- | --- | --- |
| L0 Observed | Answer questions, plan around it, publish capabilities over MCP | Interfaces, owners, capabilities |
| L1 Assisted | Open pull requests the repo's own CI and reviewers decide | Build, CI, owners per path |
| L2 Governed | Run the full gates | Declared contracts, tests mapped to routes, rules |
| L3 Delivered | Deploy through an adapter, release by flag | Deploy target, flags, telemetry, runtime evidence |
| L4 Platform-native | Everything | Gaps to the template contract (checked by the tool, not here) |
| Rebuild | Replace capabilities behind parity tests | Rules, table access, auth per route, schedules |
"""

from __future__ import annotations

from typing import Any

from .catalog import domain_for
from .models import ComponentSummary, EdgeKind, RepoInventory, RepoSnapshot, RuntimeStatus, SystemGraph
from .queries import estate_graph
from .store import Store

LEVELS = ("L0", "L1", "L2", "L3", "L4", "rebuild")
_CALLS = {EdgeKind.HTTP, EdgeKind.GRPC, EdgeKind.SOAP, EdgeKind.EJB, EdgeKind.PROCEDURE, EdgeKind.TOPIC}


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _check(record: list[str], controls: list[str]) -> dict[str, Any]:
    return {"record_complete": not record, "record_missing": record, "controls_missing": controls}


def component_levels(
    s: ComponentSummary, snap: RepoSnapshot, inv: RepoInventory | None, graph: SystemGraph
) -> dict[str, Any]:
    me = _ident(s)
    mine = [e for e in graph.edges if me in (e.source, e.target)]
    routes = [f"{r.method} {r.path}" for r in s.provides_routes]
    declared = set(snap.declared.routes)
    interfaces = bool(routes or s.provides_grpc or s.provides_soap or s.provides_ejb or s.provides_procedures)
    model_caps = [c for c in s.capabilities if c.source == "model"]

    out: dict[str, Any] = {}
    record, controls = [], []
    if not interfaces and not s.calls and not s.produces and not s.consumes:
        record.append("no interfaces or calls found: the code may be in a language Estate Mapper doesn't read")
    if not (s.owners or snap.owners):
        record.append("owners: no CODEOWNERS entry and no committers found")
    if interfaces and not model_caps:
        record.append("capabilities: none proposed by the model yet (run with --live)")
    out["L0"] = _check(record, controls)

    record, controls = [], []
    if s.role == "unknown" and not s.artifacts:
        record.append("build: no build file or Dockerfile found for this component")
    if inv is not None and not inv.ci:
        controls.append("CI that runs on pull requests")
    controls.append("branch protection with required checks (check in the SCM; Estate Mapper can't see it)")
    if not s.owners:
        controls.append("a CODEOWNERS entry for this component's directory")
    out["L1"] = _check(record, controls)

    record, controls = [], []
    undeclared = [r for r in routes if r not in declared]
    if undeclared:
        controls.append(f"contracts for {len(undeclared)} of {len(routes)} routes (OpenAPI)")
    untested = [r for r in routes if r not in s.tested_routes]
    if untested:
        controls.append(f"tests calling {len(untested)} of {len(routes)} routes")
    if interfaces and not s.rules:
        record.append("rules: no business rules mapped (needs a live run)")
    consumed = {e.detail for e in graph.edges if e.source == me and e.kind == EdgeKind.HTTP}
    if consumed:
        controls.append(f"consumer contract tests for {len(consumed)} APIs it calls")
    out["L2"] = _check(record, controls)

    record, controls = [], []
    if inv is not None and not inv.deploy and s.role in ("service", "frontend"):
        record.append("deployment: no Dockerfile, chart or manifest found")
    if not s.flags:
        controls.append("a feature-flag client")
    if not s.telemetry:
        controls.append("tracing and metrics (OpenTelemetry or an APM agent)")
    seen = [e for e in mine if e.kind in _CALLS and e.runtime != RuntimeStatus.UNKNOWN]
    if [e for e in mine if e.kind in _CALLS] and not seen:
        record.append("runtime: none of its calls has runtime evidence yet")
    controls.append("a deployment adapter for the domain")
    out["L3"] = _check(record, controls)

    out["L4"] = _check([], ["the template contract (checked by `valxel repos check`, not by Estate Mapper)"])

    record, controls = [], []
    if interfaces and not s.rules:
        record.append("rules: none mapped")
    unknown = sorted(t for t, cs in graph.table_access.items() if cs.get(me) == "unknown")
    if unknown:
        record.append(f"table access: read or write unknown for {len(unknown)} tables (ORM entities)")
    no_auth = [f"{r.method} {r.path}" for r in s.provides_routes if r.auth is None]
    if no_auth:
        record.append(f"auth: nothing at {len(no_auth)} of {len(routes)} routes (check for a global filter)")
    controls.append("characterization tests at each interface, run against the legacy code")
    out["rebuild"] = _check(record, controls)

    supported = None
    for level in ("L0", "L1", "L2", "L3"):
        if not out[level]["record_complete"]:
            break
        supported = level
    return {"component": me, "role": s.role, "record_supports": supported, "levels": out}


def level_report(
    store: Store,
    domain: str | None = None,
    prefix: str = "",
    overrides: dict[str, str] | None = None,
    owners_as_domains: bool = False,
) -> dict[str, Any]:
    graph = estate_graph(store)
    snaps = {s.repo: s for s in store.snapshots()}
    inventories: dict[str, RepoInventory] = {}
    for snap in snaps.values():
        for inv in store.inventories(snap.job_id):
            if inv.repo == snap.repo:
                inventories[snap.repo] = inv
    domains: dict[str, list[dict[str, Any]]] = {}
    for s in graph.components:
        if s.role == "test":
            continue
        d = domain_for(s, prefix, overrides, owners_as_domains)
        if domain is not None and d != domain:
            continue
        domains.setdefault(d, []).append(component_levels(s, snaps[s.repo], inventories.get(s.repo), graph))
    order = {lvl: i for i, lvl in enumerate(("L0", "L1", "L2", "L3"))}
    out = {}
    for d, comps in sorted(domains.items()):
        lows = [c["record_supports"] for c in comps]
        lowest = None if None in lows else min(lows, key=lambda x: order[x])
        out[d] = {"record_supports": lowest, "components": comps}
    return {"domains": out}
