"""The readiness check the tool runs before it takes a feature that changes a legacy repo.

Five checks, each `pass`, `warn`, `fail` or `needs_input`:

1. mapped and fresh: nothing under the touched components' directories changed since they were
   mapped (in a monorepo, commits elsewhere in the repo don't count);
2. catalogued: every touched component has an approved entry in its domain catalog;
3. edges seen at runtime: runtime facts cover every edge the touched components take part in;
4. a safety net: tests under each touched component, and a declared contract (OpenAPI, .proto) for
   every interface another component uses;
5. a deployment adapter is registered for the repo;
6. every external system the touched components reach has a test double (a sandbox, a stub or a
   contract) recorded in the catalog, so a change can be tested without calling the real system.

Estate Mapper answers what it can see. The catalog and the adapter live elsewhere, so the caller passes
them; without them those checks say `needs_input` rather than guess. A repo is ready when no check
fails or needs input. Every failed check comes with the task that fixes it, which becomes the
feature's first task: raising the touched code in place, never a waiver."""

from __future__ import annotations

import subprocess
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import evidence
from .catalog import _provides
from .gitutil import GitError, trees_at
from .models import EdgeKind, RuntimeStatus
from .queries import NotFound, estate_graph
from .store import Store

PASS, WARN, FAIL, NEEDS_INPUT = "pass", "warn", "fail", "needs_input"

# What the tool falls back to when a pipeline lacks a capability (see the target-state architecture).
FALLBACKS = {
    "change_set_envs": "verify in shared staging, one feature at a time per environment",
    "flags": "add the flag client while raising the code to L2; until then release in a window "
    "with a person approving (manual G6)",
    "cohort_metrics": "compare service metrics before and after the release window",
    "automated_rollback": "redeploy the previous artifact through the adapter, from a runbook (manual rollback)",
}


def _check(name: str, status: str, detail: str, fix: str | None = None, items: list[Any] | None = None) -> dict:
    out: dict[str, Any] = {"check": name, "status": status, "detail": detail}
    if items:
        out["items"] = items
    if fix and status in (FAIL, NEEDS_INPUT):
        out["fix"] = fix
    return out


def _head(source: str) -> str | None:
    try:
        if source.startswith("https://"):
            out = subprocess.run(
                ["git", "ls-remote", "--", source, "HEAD"], capture_output=True, text=True, timeout=30, check=True
            ).stdout
            return out.split()[0] if out.strip() else None
        cmd = ["git", "-C", str(Path(source)), "rev-parse", "HEAD"]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=True).stdout
        return out.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def _trees(source: str, head: str, roots: list[str]) -> dict[str, str] | None:
    try:
        with tempfile.TemporaryDirectory() as tmp:
            return trees_at(source, head, roots, Path(tmp))
    except (OSError, subprocess.SubprocessError, GitError):
        return None


def readiness(
    store: Store,
    repo: str,
    *,
    components: list[str] | None = None,
    head: str | None = None,
    catalog: list[dict] | None = None,
    adapter: dict | None = None,
) -> dict[str, Any]:
    snap = store.get_snapshot(repo)
    if snap is None:
        return {
            "repo": repo,
            "ready": False,
            "checks": [_check("mapped", FAIL, f"{repo} has not been mapped", f"run Estate Mapper on {repo}")],
            "first_tasks": [f"run Estate Mapper on {repo}"],
        }
    graph = estate_graph(store)
    mine = {s.component: s for s in snap.summaries}
    if components:
        wanted = [c.removeprefix(f"{repo}/") for c in components]
        unknown = [c for c in wanted if c not in mine]
        if unknown:
            raise NotFound(f"{repo} has no component {', '.join(unknown)}; it has {', '.join(sorted(mine))}")
    else:
        wanted = sorted(mine)
    touched = {f"{repo}/{c}" for c in wanted}
    checks = [
        _fresh(snap, [mine[c] for c in wanted], head),
        _catalogued(touched, catalog),
        _runtime(touched, graph),
        _safety_net(snap, [mine[c] for c in wanted], graph),
        _adapter(adapter),
        _externals(touched, graph, catalog),
    ]
    ready = all(c["status"] in (PASS, WARN) for c in checks)
    return {
        "repo": repo,
        "commit": snap.commit,
        "components": sorted(touched),
        "ready": ready,
        "checks": checks,
        "first_tasks": [c["fix"] for c in checks if c.get("fix")],
    }


def _fresh(snap, summaries, head: str | None) -> dict:
    head = head or _head(snap.source)
    if head is None:
        return _check(
            "mapped_and_fresh",
            NEEDS_INPUT,
            f"mapped at {snap.commit[:12]}, but the head of {snap.source} couldn't be read",
            "pass the head commit of the default branch",
        )
    if head == snap.commit:
        return _check("mapped_and_fresh", PASS, f"mapped at the head, {snap.commit[:12]}")
    roots = {s.component: s.root for s in summaries}
    recorded = {c: snap.component_trees.get(c) for c in roots}
    now = _trees(snap.source, head, sorted(set(roots.values()))) if all(recorded.values()) else None
    if now is None:  # no fingerprints to compare: the whole repo has to be at the head
        return _check(
            "mapped_and_fresh",
            FAIL,
            f"mapped at {snap.commit[:12]}; the default branch is at {head[:12]}",
            "run Estate Mapper on the repo again (only changed units are mapped)",
        )
    changed = sorted(c for c, root in roots.items() if now.get(root) != recorded[c])
    if changed:
        paths = sorted({roots[c] for c in changed})
        return _check(
            "mapped_and_fresh",
            FAIL,
            f"changed since they were mapped: {', '.join(changed)}",
            f"run Estate Mapper on {snap.repo} with paths {', '.join(paths)} (only changed units are mapped)",
        )
    return _check(
        "mapped_and_fresh",
        PASS,
        f"nothing under the touched components changed since mapping (repo head {head[:12]}, "
        f"mapped at {snap.commit[:12]})",
    )


def _catalogued(touched: set[str], catalog: list[dict] | None) -> dict:
    if catalog is None:
        return _check(
            "catalogued",
            NEEDS_INPUT,
            "no domain catalog was given",
            "pass the domain catalog's entries (catalog.yaml in the domain's governance repo)",
        )
    by_id = {e.get("id"): e for e in catalog}
    problems = []
    for t in sorted(touched):
        e = by_id.get(t)
        if e is None:
            problems.append(f"{t}: no entry")
        elif e.get("status") != "approved":
            problems.append(f"{t}: {e.get('status', 'draft')}")
    if problems:
        return _check(
            "catalogued",
            FAIL,
            "touched components without an approved catalog entry",
            "draft the catalog entries and have the domain's owners approve them",
            problems,
        )
    return _check("catalogued", PASS, "every touched component has an approved entry")


# What traces can show. Module dependencies are build-time; EJB, mail, file, directory, broker and
# SDK traffic usually isn't traced, so those edges are listed rather than failed.
_OBSERVABLE = {EdgeKind.HTTP, EdgeKind.GRPC, EdgeKind.TOPIC, EdgeKind.SOAP, EdgeKind.DATABASE}


def _runtime(touched: set[str], graph) -> dict:
    issues = evidence.unavailable(graph, touched)
    if issues:
        return _check(
            "edges_seen_at_runtime",
            FAIL,
            "runtime evidence is stale, incomplete or undated",
            "refresh the affected runtime sources",
            issues,
        )
    touching = [e for e in graph.edges if e.source in touched or e.target in touched]
    edges = [e for e in touching if e.kind in _OBSERVABLE]
    unobservable = [e for e in touching if e.kind not in _OBSERVABLE and e.kind != EdgeKind.MODULE]
    unseen = [
        f"{e.source} -> {e.target} [{e.kind.value}] {e.detail}" for e in edges if e.runtime == RuntimeStatus.UNKNOWN
    ]
    code_only = [
        f"{e.source} -> {e.target} [{e.kind.value}] {e.detail}" for e in edges if e.runtime == RuntimeStatus.CODE_ONLY
    ]
    runtime_only = [
        f"{e.source} -> {e.target} [{e.kind.value}] {e.detail}"
        for e in edges
        if e.runtime == RuntimeStatus.RUNTIME_ONLY
    ]
    internal_unresolved = graph.unresolved_calls
    if unseen:
        return _check(
            "edges_seen_at_runtime",
            FAIL,
            f"{len(unseen)} of {len(edges)} edges have no runtime facts",
            "load runtime facts for these components (observability MCP server: valxel-obs runtime --push)",
            unseen,
        )
    notes = []
    if runtime_only:
        notes += [f"seen only at runtime (the code graph missed it): {x}" for x in runtime_only]
    if code_only:
        notes += [f"in code but not seen at runtime (dead, rare or misnamed): {x}" for x in code_only]
    if unobservable:
        notes.append(
            f"{len(unobservable)} edges of kinds traces rarely show (EJB, mail, file, SDK): check them by hand"
        )
    if internal_unresolved:
        notes.append(
            f"{len(internal_unresolved)} calls in the estate are unresolved; any of them could be a consumer "
            "of a touched component (see estate coverage)"
        )
    if notes:
        return _check("edges_seen_at_runtime", WARN, f"{len(edges)} edges, all with runtime facts", items=notes)
    return _check("edges_seen_at_runtime", PASS, f"{len(edges)} edges, all confirmed at runtime")


def _safety_net(snap, summaries, graph) -> dict:
    problems, notes = [], []
    anyone = defaultdict(str)  # domains don't matter here, only who consumes what
    for s in summaries:
        n = snap.test_files.get(s.component, 0)
        if n == 0:
            problems.append(f"{s.component}: no test files")
        # The same reading of interfaces and consumers as the catalog, so the two never disagree.
        for i in _provides(s, snap, graph, anyone):
            if not i["consumers"]:
                continue
            if i["kind"] == "topic":
                notes.append(f"{s.component}: topic {i['name']} is consumed; topic contracts aren't checked yet")
            elif not i["declared"]:
                contract = "OpenAPI contract" if i["kind"] == "http" else ".proto in the repo"
                problems.append(f"{s.component}: {i['name']} is used by others but has no {contract}")
        if n:
            notes.append(f"{s.component}: {n} test files; whether they pin the code being changed is checked at G4")
    if problems:
        return _check(
            "safety_net",
            FAIL,
            "the touched code isn't covered well enough to change safely",
            "add characterization tests around the code being changed and contracts for the interfaces "
            "it touches (L1-L2 for the touched part)",
            problems + notes,
        )
    return _check("safety_net", WARN if notes else PASS, "tests and declared contracts are in place", items=notes)


def _adapter(adapter: dict | None) -> dict:
    if not adapter:
        return _check(
            "deployment_adapter",
            NEEDS_INPUT,
            "no deployment adapter is registered for this repo",
            "register a deployment adapter for the repo's pipeline",
        )
    caps = adapter.get("capabilities") or {}
    missing = [f"{c}: {FALLBACKS[c]}" for c in FALLBACKS if not caps.get(c)]
    name = adapter.get("name", "adapter")
    if missing:
        return _check("deployment_adapter", WARN, f"{name}: falls back where the pipeline lacks support", items=missing)
    return _check("deployment_adapter", PASS, f"{name}: full support")


TEST_DOUBLES = {"sandbox", "stub", "contract"}


def _externals(touched: set[str], graph, catalog: list[dict] | None) -> dict:
    deps = sorted(
        {(e.source, e.target) for e in graph.edges if e.source in touched and (e.target or "").startswith("external:")}
    )
    exposed = []
    for x in graph.exposures:
        if x.component in touched and x.via != "context-root":
            where = (f" at {x.host}" if x.host else "") + (f" {', '.join(x.paths)}" if x.paths else "")
            exposed.append(f"{x.component} is reached from outside via {x.via}{where}")
    if not deps:
        return _check("external_systems", WARN if exposed else PASS, "no external systems reached", items=exposed)
    if catalog is None:
        return _check(
            "external_systems",
            NEEDS_INPUT,
            f"{len(deps)} external dependencies; their test doubles are recorded in the domain catalog",
            "pass the domain catalog's entries",
            [f"{s} -> {t}" for s, t in deps],
        )
    doubles = {
        (e.get("id"), x.get("id")): x.get("test_double") for e in catalog for x in e.get("external_dependencies") or []
    }
    missing = [f"{s} -> {t}" for s, t in deps if doubles.get((s, t)) not in TEST_DOUBLES]
    if missing:
        return _check(
            "external_systems",
            FAIL,
            "external systems without a sandbox, stub or contract to test against",
            "record a test double (sandbox, stub or contract) for each external system in the catalog, "
            "and provide it in the change-set environment",
            missing + exposed,
        )
    status = WARN if exposed else PASS
    return _check(
        "external_systems", status, f"{len(deps)} external dependencies, each with a test double", items=exposed
    )
