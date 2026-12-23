"""Scoring and the planner: from a domain's confirmed capabilities to an ordered set of work
packages the tool picks up as a program.

Scores come from the graph and runtime evidence, each 1 to 5 with the signals behind it:

- criticality: how many components depend on it, whether users reach it (exposure), whether its
  edges carry traffic at runtime;
- risk of change: edges that cross domains, tables it writes that others use, external systems,
  calls with no runtime evidence, routes no test calls;
- effort: interfaces and rules to carry over, and the units of code behind it.

Value is an owner input (1 to 5, default 3), never inferred. Priority = value x criticality /
(risk + effort). Churn from git history, where the repo is local, is shown beside the scores.

The planner orders packages by the domain's strategy: outside-in (strangler: entry points first,
behind a facade) or bottom-up (providers before their consumers, from the graph's dependencies).
Capabilities that depend on each other both ways go in one package. The first package is a walking
skeleton: one moderately critical, low-risk capability end to end. Every package starts `blocked`
until its characterization tests exist and its readiness checks pass.

For a domain raised in place rather than rebuilt, the packages are the level report's missing
controls, one per component."""

from __future__ import annotations

import re
import subprocess
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .catalog import domain_for
from .levels import level_report
from .models import Capability, ComponentSummary, EdgeKind, RuntimeStatus, SystemGraph
from .queries import NotFound, estate_graph
from .store import Store

READINESS = [
    "mapped_and_fresh",
    "catalogued",
    "edges_seen_at_runtime",
    "safety_net",
    "deployment_adapter",
    "external_systems",
]
_CALLS = {
    EdgeKind.HTTP,
    EdgeKind.GRPC,
    EdgeKind.SOAP,
    EdgeKind.EJB,
    EdgeKind.PROCEDURE,
    EdgeKind.TOPIC,
    EdgeKind.MODULE,
}


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _clamp(x: float) -> int:
    return max(1, min(5, round(x)))


def churn(source: str, root: str, days: int = 180) -> int | None:
    """Commits that touched the component's directory in the last `days`, when the repo is local."""
    if not Path(source).is_dir():
        return None
    path = "." if root in (".", "") else root
    try:
        out = subprocess.run(
            ["git", "-C", source, "log", f"--since={days} days ago", "--oneline", "--", path],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return None
    return len(out.splitlines())


def score(
    cap: Capability,
    s: ComponentSummary,
    graph: SystemGraph,
    domain: dict[str, str],
    value: int = 3,
    commits: int | None = None,
) -> dict[str, Any]:
    me = _ident(s)
    inbound = [e for e in graph.edges if e.target == me and e.kind in _CALLS]
    outbound = [e for e in graph.edges if e.source == me and e.kind in _CALLS]
    fan_in = len({e.source for e in inbound})
    exposed = any(x.component == me for x in graph.exposures)
    traffic = [e for e in inbound + outbound if e.runtime == RuntimeStatus.CONFIRMED]
    cross = [e for e in inbound + outbound if e.target and domain.get(e.source) != domain.get(e.target)]
    writes_shared = sorted(t for t, cs in graph.table_access.items() if cs.get(me) in ("write", "both") and len(cs) > 1)
    externals = sorted({e.target for e in outbound if e.target and e.target.startswith("external:")})
    untraced = [e for e in outbound if e.runtime in (RuntimeStatus.UNKNOWN, RuntimeStatus.CODE_ONLY)]
    routes = {f"{r.method} {r.path}" for r in s.provides_routes}
    untested = [u for u in cap.uses if u in routes and u not in s.tested_routes]
    rules = [r for r in s.rules if any(ev.path in {e.path for e in cap.evidence} for ev in r.evidence)] or s.rules

    criticality = _clamp(1 + min(fan_in, 2) + (1 if exposed else 0) + (1 if traffic else 0))
    risk = _clamp(
        1 + min(len(cross), 2) + (1 if writes_shared else 0) + min(len(externals), 1) + (1 if untested else 0)
    )
    effort = _clamp(1 + len(cap.uses) / 4 + len(rules) / 4 + len(s.units) / 6)
    return {
        "criticality": criticality,
        "risk": risk,
        "effort": effort,
        "value": value,
        "priority": round(value * criticality / (risk + effort), 2),
        "signals": {
            "fan_in": fan_in,
            "exposed": exposed,
            "edges_with_traffic": len(traffic),
            "cross_domain_edges": len(cross),
            "writes_shared_tables": writes_shared,
            "external_systems": externals,
            "untraced_calls": len(untraced),
            "untested_routes": untested,
            "interfaces": len(cap.uses),
            "rules": len(rules),
            "units": len(s.units),
            "churn_180d": commits,
        },
    }


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def _order(caps: list[dict[str, Any]], deps: dict[str, set[str]], strategy: str) -> tuple[list[list[str]], list[str]]:
    """Package groups in order, and the cycles merged. Bottom-up: a capability after everything it
    depends on, priority breaking ties. Outside-in: entry points first, by priority; old and new run
    side by side behind the facade, so a consumer moves before its providers."""
    prio = {c["id"]: c["scores"]["priority"] for c in caps}
    exposed = {c["id"]: c["scores"]["signals"]["exposed"] for c in caps}
    if strategy == "outside-in":
        ids = sorted(prio, key=lambda i: (not exposed[i], -prio[i], i))
        return [[i] for i in ids], []
    remaining = {i: set(deps.get(i, set())) & set(prio) for i in prio}
    groups: list[list[str]] = []
    cycles: list[str] = []
    while remaining:
        free = sorted((i for i, d in remaining.items() if not d), key=lambda i: (-prio[i], i))
        if not free:  # a cycle: everything left that waits on each other moves together
            stuck = sorted(remaining, key=lambda i: (-prio[i], i))
            cycles.append(", ".join(stuck))
            groups.append(stuck)
            break
        for i in free:
            groups.append([i])
            del remaining[i]
        for d in remaining.values():
            d.difference_update(free)
    return groups, cycles


def plan(
    store: Store,
    domain: str,
    program: str,
    *,
    path: str = "rebuild",
    level: str = "L2",
    strategy: str | None = None,
    values: dict[str, int] | None = None,
    prefix: str = "",
    overrides: dict[str, str] | None = None,
    firm: int = 5,
    approved: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A program's brief, plan and packages for one domain. `path`: rebuild (capability by
    capability) or raise (to `level`, in place). `firm`: packages fully specified; the rest of the
    order is an outline."""
    graph = estate_graph(store)
    if approved is not None:
        # A partial map would silently reassign new components by organization.
        current = {_ident(c) for c in graph.components}
        if set(approved) != current or not all(owner.strip() for owner in approved.values()):
            raise NotFound("The approved component map differs from this workspace. Review the domain map again.")
        overrides = approved
    domains = {_ident(c): domain_for(c, prefix, overrides) for c in graph.components}
    members = [c for c in graph.components if domains[_ident(c)] == domain and c.role != "test"]
    if not members:
        raise NotFound(f"no components in domain {domain}")
    values = values or {}
    snaps = {s.repo: s for s in store.snapshots()}
    sources = {_ident(c): snaps[c.repo].commit for c in members}
    now = datetime.now(UTC).date().isoformat()
    if path == "raise":
        return _raise_plan(store, domain, program, level, members, prefix, overrides, now)

    exposed_domain = any(x.component in {_ident(c) for c in members} for x in graph.exposures)
    strategy = strategy or (
        "outside-in" if exposed_domain or any(c.role == "frontend" for c in members) else "bottom-up"
    )
    caps: list[dict[str, Any]] = []
    by_comp: dict[str, list[str]] = defaultdict(list)
    for s in members:
        snap = snaps[s.repo]
        commits = churn(snap.source, s.root)
        for cap in s.capabilities:
            entry = {
                "id": cap.id,
                "name": cap.name,
                "component": cap.component,
                "uses": cap.uses,
                "source": cap.source,
                "scores": score(cap, s, graph, domains, values.get(cap.id, 3), commits),
            }
            caps.append(entry)
            by_comp[cap.component].append(cap.id)
    if not caps:
        raise NotFound(f"domain {domain} has no capabilities yet: map it first, live")
    comp_deps: dict[str, set[str]] = defaultdict(set)
    for e in graph.edges:
        if e.target in by_comp and e.source in by_comp and e.source != e.target and e.kind in _CALLS:
            comp_deps[e.source].add(e.target)
    deps = {c["id"]: {d for t in comp_deps[c["component"]] for d in by_comp[t]} for c in caps}
    groups, cycles = _order(caps, deps, strategy)

    skeleton = next(
        (
            c["id"]
            for c in sorted(caps, key=lambda c: (c["scores"]["risk"], -c["scores"]["criticality"]))
            if 2 <= c["scores"]["criticality"] <= 3 or len(caps) == 1
        ),
        groups[0][0],
    )
    if [skeleton] in groups:  # first, whatever the strategy; a skeleton inside a cycle keeps its group
        groups.remove([skeleton])
        groups.insert(0, [skeleton])

    by_id = {c["id"]: c for c in caps}
    pkg_of: dict[str, str] = {}
    packages = []
    for n, group in enumerate(groups, 1):
        pid = f"{_slug(domain)}-{n:02d}-{_slug(by_id[group[0]]['name'])}"
        for cid in group:
            pkg_of[cid] = pid
        comps = sorted({by_id[c]["component"] for c in group})
        if n > firm:
            packages.append(
                {"id": pid, "capabilities": group, "status": "outline", "scores": by_id[group[0]]["scores"]}
            )
            continue
        consumers = sorted(
            {e.source for e in graph.edges if e.target in comps and e.source not in comps and e.kind in _CALLS}
        )
        externals = sorted(
            {e.target for e in graph.edges if e.source in comps and e.target and e.target.startswith("external:")}
        )
        tables = sorted({t for t, cs in graph.table_access.items() if any(c in cs for c in comps)})
        packages.append(
            {
                "id": pid,
                "capabilities": group,
                "path": "rebuild",
                "source_commits": {c: sources[c] for c in comps},
                "walking_skeleton": group == [skeleton],
                "scope": {
                    "components": comps,
                    "interfaces": sorted({u for c in group for u in by_id[c]["uses"]}),
                    "tables": tables,
                },
                "contracts_to_keep": [
                    {"interfaces": sorted({u for c in group for u in by_id[c]["uses"]}), "consumers": consumers}
                ],
                "depends_on": sorted(
                    {pkg_of[d] for c in group for d in deps.get(c, set()) if d in pkg_of and pkg_of[d] != pid}
                ),
                "test_doubles": dict.fromkeys(externals),  # owners choose: sandbox, stub or contract
                "readiness": READINESS,
                "acceptance": f"characterization tests at {len(by_id[group[0]]['uses'])} interfaces pass "
                "against the new code; the component's rules carried over",
                "rollout": {
                    "flag": f"{_slug(domain)}.{_slug(by_id[group[0]]['name'])}.v2",
                    "cohort": "5%",
                    "compare": "error rate and outputs",
                },
                "scores": by_id[group[0]]["scores"],
                "status": "blocked",
                "blocked_by": "characterization tests not written; readiness not checked",
            }
        )
    brief = {
        "program": program,
        "domain": domain,
        "path": "rebuild",
        "strategy": strategy,
        "drafted": now,
        "walking_skeleton": skeleton,
        "cycles": cycles,
        "placeholders": [c["id"] for c in caps if c["source"] == "routes"],
        "capabilities": sorted(caps, key=lambda c: -c["scores"]["priority"]),
    }
    return {"brief": brief, "packages": packages}


def _raise_plan(store, domain, program, level, members, prefix, overrides, now) -> dict[str, Any]:
    report = level_report(store, domain, prefix, overrides)["domains"].get(domain, {"components": []})
    order = ["L0", "L1", "L2", "L3", "L4"]
    wanted = order[: order.index(level) + 1] if level in order else order
    packages = []
    for comp in report["components"]:
        tasks = [t for lvl in wanted for t in comp["levels"][lvl]["controls_missing"]]
        gaps = [t for lvl in wanted for t in comp["levels"][lvl]["record_missing"]]
        if not tasks and not gaps:
            continue
        name = comp["component"].rsplit("/", 1)[-1]
        packages.append(
            {
                "id": f"{_slug(domain)}-raise-{_slug(name)}-{level.lower()}",
                "path": "raise",
                "level": level,
                "scope": {"components": [comp["component"]]},
                "tasks": tasks,
                "record_gaps": gaps,
                "readiness": READINESS[:2],
                "status": "blocked" if gaps else "ready",
                "blocked_by": "the record is missing facts for this level" if gaps else None,
            }
        )
    brief = {"program": program, "domain": domain, "path": "raise", "level": level, "drafted": now}
    return {"brief": brief, "packages": packages}


def write_program(result: dict[str, Any], out: Path) -> Path:
    """`programs/<id>/`: brief.md, plan.yaml and one file per package, for a pull request to
    estate-governance. Merging the pull request is the G1-P approval."""
    import yaml

    brief = result["brief"]
    root = out / "programs" / brief["program"]
    (root / "packages").mkdir(parents=True, exist_ok=True)
    plan_doc = {**brief, "packages": [{"id": p["id"], "status": p["status"]} for p in result["packages"]]}
    (root / "plan.yaml").write_text(yaml.safe_dump(plan_doc, sort_keys=False, allow_unicode=True))
    for p in result["packages"]:
        (root / "packages" / f"{p['id']}.yaml").write_text(yaml.safe_dump(p, sort_keys=False, allow_unicode=True))
    lines = [
        f"# Program {brief['program']}: {brief['domain']}",
        "",
        f"Path: {brief['path']}"
        + (f", strategy {brief['strategy']}" if brief.get("strategy") else "")
        + (f", to {brief['level']}" if brief.get("level") else "")
        + f". Drafted {brief['drafted']}.",
        "",
        f"{len(result['packages'])} packages; every one starts blocked until its characterization tests and "
        "readiness checks pass. Approve by merging this pull request (G1-P).",
    ]
    if brief.get("walking_skeleton"):
        lines += ["", f"Walking skeleton: {brief['walking_skeleton']}."]
    if brief.get("cycles"):
        lines += ["", "Moved together because they depend on each other: " + "; ".join(brief["cycles"]) + "."]
    if brief.get("placeholders"):
        lines += [
            "",
            f"{len(brief['placeholders'])} capabilities are placeholders from routes (an offline run); "
            "map it live before approving.",
        ]
    (root / "brief.md").write_text("\n".join(lines) + "\n")
    return root


def load_program(programs: Path, program: str) -> dict[str, Any]:
    import yaml

    root = programs / "programs" / program
    if not (root / "plan.yaml").exists():
        raise NotFound(f"no program {program} under {programs}")
    plan_doc = yaml.safe_load((root / "plan.yaml").read_text())
    pkgs = {f.stem: yaml.safe_load(f.read_text()) for f in sorted((root / "packages").glob("*.yaml"))}
    return {"plan": plan_doc, "packages": pkgs}


def next_packages(programs: Path, program: str, domain: str | None = None) -> list[dict[str, Any]]:
    """Packages released to the tool and free to start: status `released`, and everything they
    depend on `done`."""
    prog = load_program(programs, program)
    pkgs = prog["packages"]
    done = {i for i, p in pkgs.items() if p.get("status") == "done"}
    return [
        p
        for p in pkgs.values()
        if p.get("status") == "released"
        and set(p.get("depends_on", [])) <= done
        and (domain is None or prog["plan"].get("domain") == domain)
    ]
