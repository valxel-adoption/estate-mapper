"""Questions agents and people ask of a mapped estate. The jobs API and the MCP tools both answer
through these functions, so a console view and an agent's tool call never disagree.

Answers come from the estate graph, the join of every repo's latest mapping, and every answer
carries the evidence it rests on."""

from __future__ import annotations

from typing import Any

from .models import ComponentSummary, RuntimeStatus, SystemGraph
from .store import Store


class NotFound(LookupError):
    pass


def estate_graph(store: Store) -> SystemGraph:
    graph = store.get_estate()
    if graph is None:
        raise NotFound("nothing in the estate has been mapped yet")
    return graph


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _ev(ev: Any) -> dict[str, Any]:
    return {"path": ev.path, "line": ev.line, "quote": ev.quote}


def find_capability(store: Store, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Components whose routes, gRPC services, topics, tables, domain terms or recorded
    responsibilities mention the query (all words must match)."""
    words = [w for w in query.lower().split() if w]
    if not words:
        return []
    graph = estate_graph(store)
    hits = []
    for s in graph.components:
        found: list[dict[str, Any]] = []
        candidates = (
            [(f"{r.method} {r.path}", r.evidence) for r in s.provides_routes]
            + [(f"gRPC {g.service} {' '.join(g.methods)}", g.evidence) for g in s.provides_grpc]
            + [(f"topic {t.name} ({t.direction})", t.evidence) for t in s.produces + s.consumes]
            + [(f"table {e.table}", e.evidence) for e in s.tables]
            + [(c.text, c.evidence[0]) for c in s.responsibilities]
        )
        haystack_name = f"{s.component} {' '.join(s.domain_terms)}".lower()
        for label, ev in candidates:
            if all(w in f"{label} {haystack_name}".lower() for w in words):
                found.append({"match": label, "evidence": _ev(ev)})
        if found:
            hits.append({"component": _ident(s), "matches": found[:10], "score": len(found)})
    hits.sort(key=lambda h: -h["score"])
    return hits[:limit]


def _resolve(graph: SystemGraph, target: str) -> set[str]:
    """Components a name refers to: a component, a gRPC service, an EJB, a SOAP service, a route or a
    topic. An external system (its id or label, such as "api.stripe.com") refers to itself."""
    t = target.strip()
    idents = {_ident(s) for s in graph.components}
    if t in idents:
        return {t}
    ext = {x.id for x in graph.externals if t in (x.id, x.label)}
    if ext:
        return ext
    by_name = {s.component.lower(): _ident(s) for s in graph.components}
    if t.lower() in by_name:
        return {by_name[t.lower()]}
    found = set()
    for s in graph.components:
        if any(g.service == t for g in s.provides_grpc) or any(p.name == t for p in s.produces):
            found.add(_ident(s))
        if any(b.name == t or t in b.interfaces for b in s.provides_ejb) or any(w.name == t for w in s.provides_soap):
            found.add(_ident(s))
        if any(f"{r.method} {r.path}" == t or r.path == t for r in s.provides_routes):
            found.add(_ident(s))
    return found


def consumers_of(store: Store, target: str) -> dict[str, Any]:
    graph = estate_graph(store)
    providers = _resolve(graph, target)
    if not providers:
        raise NotFound(f"nothing in the estate matches {target!r}")
    edges = [e for e in graph.edges if e.target in providers]
    return {
        "providers": sorted(providers),
        "consumers": [
            {
                "consumer": e.source,
                # Source revision only. Topic edges can also contain evidence from the target.
                "commit": graph.component_commits.get(e.source) if e.evidence else None,
                "provider": e.target,
                "kind": e.kind.value,
                "detail": e.detail,
                "runtime": e.runtime.value,
                "evidence": [_ev(v) for v in e.evidence],
            }
            for e in sorted(edges, key=lambda e: (e.source, e.detail))
        ],
    }


def impact_of_change(store: Store, target: str, depth: int = 2) -> dict[str, Any]:
    """Who is affected if a component (or the service, route or topic it provides) changes:
    direct consumers, their consumers up to `depth`, and components sharing its tables."""
    graph = estate_graph(store)
    start = _resolve(graph, target)
    if not start:
        raise NotFound(f"nothing in the estate matches {target!r}")
    levels: list[list[str]] = []
    seen = set(start)
    frontier = set(start)
    for _ in range(max(1, depth)):
        nxt = {e.source for e in graph.edges if e.target in frontier} - seen
        if not nxt:
            break
        levels.append(sorted(nxt))
        seen |= nxt
        frontier = nxt
    shared = {t: owners for t, owners in graph.shared_tables.items() if start & set(owners)}
    return {"changed": sorted(start), "affected_by_level": levels, "shared_tables": shared}


def repo_status(store: Store, repo: str) -> dict[str, Any]:
    """Whether a repo has been mapped: the base of conformance level L0."""
    snap = store.get_snapshot(repo)
    if snap is None:
        return {"repo": repo, "mapped": False}
    return {
        "repo": repo,
        "mapped": True,
        "job_id": snap.job_id,
        "commit": snap.commit,
        "mapped_at": snap.mapped_at.isoformat(),
        "components": [c.component for c in snap.summaries],
        "units": snap.units,
        "needs_review": snap.needs_review,
    }


def external_systems(store: Store, target: str | None = None) -> dict[str, Any]:
    """The systems outside the estate and who uses them. With a target: a component's external
    dependencies, or the users of one external system (by id or label, e.g. "api.stripe.com")."""
    graph = estate_graph(store)
    to_ext = [e for e in graph.edges if e.target and e.target.startswith("external:")]

    def users(node_id: str) -> list[dict[str, Any]]:
        return [
            {
                "component": e.source,
                "kind": e.kind.value,
                "detail": e.detail,
                "runtime": e.runtime.value,
                "evidence": [_ev(v) for v in e.evidence],
            }
            for e in to_ext
            if e.target == node_id
        ]

    nodes = {x.id: x for x in graph.externals}
    if target:
        idents = {_ident(s) for s in graph.components}
        comps = {target} if target in idents else {i for i in idents if i.endswith("/" + target)}
        if comps:
            return {
                "components": sorted(comps),
                "external": [
                    {
                        "id": e.target,
                        "kind": e.kind.value,
                        "detail": e.detail,
                        "runtime": e.runtime.value,
                        "evidence": [_ev(v) for v in e.evidence],
                    }
                    for e in to_ext
                    if e.source in comps
                ],
            }
        matches = [x for x in graph.externals if target in (x.id, x.label) or target.lower() in x.label]
        if not matches:
            raise NotFound(f"no component or external system matches {target!r}")
        return {"systems": [{**_node(x), "users": users(x.id)} for x in matches]}
    return {"systems": [{**_node(x), "users": sorted({u["component"] for u in users(x.id)})} for x in nodes.values()]}


def _node(x: Any) -> dict[str, Any]:
    out = {"id": x.id, "kind": x.kind.value, "label": x.label, "sources": x.sources}
    if x.possibly:
        out["possibly_component"] = x.possibly
    return out


def job_manifest(store: Store, job_id: str) -> dict[str, Any]:
    """Every unit a job covered: its files, size, cache key, outcome, attempts, model, batch and
    round, and what the reviewer and the parser comparison found. Cached units appear with the
    record they reused."""
    job = store.get_job(job_id)
    if job is None:
        raise NotFound(f"no job {job_id}")
    units = [
        {
            "repo": r.repo,
            "unit": r.unit_id,
            "files": r.files,
            "est_tokens": r.est_tokens,
            "cache_key": r.cache_key,
            "status": r.status.value,
            "attempts": r.attempts,
            "model": r.model,
            "batch": r.batch,
            "round": r.round,
            "errors": r.errors[:5],
            "findings": r.findings,
            "rejected": r.rejected,
            "parse_errors": r.facts.parse_errors,
        }
        for r in sorted(store.extracts_for(job_id), key=lambda r: (r.repo, r.unit_id))
    ]
    return {"job": job_id, "counts": job.counts.model_dump(), "units": units}


def findings(store: Store) -> dict[str, Any]:
    """Parser gaps across the estate: what the model found that no parser reported, and traffic seen
    at runtime with no edge in the code. Both are leads for parser work, not errors in the graph."""
    graph = estate_graph(store)
    from_model = []
    seen: set[str] = set()
    for job in store.list_jobs():
        for r in store.extracts_for(job.job_id):
            if r.cache_key in seen:
                continue
            seen.add(r.cache_key)
            from_model += [{"repo": r.repo, "unit": r.unit_id, "finding": f} for f in r.findings]
    runtime_only = [
        {"source": e.source, "target": e.target, "kind": e.kind.value, "detail": e.detail}
        for e in graph.edges
        if e.runtime == RuntimeStatus.RUNTIME_ONLY
    ]
    return {"model_found_parser_missed": from_model, "runtime_only_edges": runtime_only}


def coverage(store: Store) -> dict[str, Any]:
    """What the estate graph covers so far: the repos mapped, the calls it cannot place yet (a
    later batch may resolve them), the external systems it found and what is reachable from outside."""
    graph = estate_graph(store)
    users: dict[str, set[str]] = {}
    for e in graph.edges:
        if e.target and e.target.startswith("external:"):
            users.setdefault(e.target, set()).add(e.source)
    return {
        "built_at": graph.built_at.isoformat() if graph.built_at else None,
        "repos": [
            {
                "repo": s.repo,
                "commit": s.commit,
                "job_id": s.job_id,
                "mapped_at": s.mapped_at.isoformat(),
                "components": len(s.summaries),
                "components_discovered": len(s.components_discovered) or len(s.summaries),
                "not_mapped_yet": sorted(set(s.components_discovered) - {c.component for c in s.summaries}),
                "needs_review": s.needs_review,
            }
            for s in store.snapshots()
        ],
        "components": len(graph.components),
        "edges": len(graph.edges),
        "unresolved_internal": [
            {
                "caller": c.source,
                "kind": c.kind.value,
                "detail": c.detail,
                "evidence": _ev(c.evidence[0]) if c.evidence else None,
            }
            for c in graph.unresolved_calls
        ],
        "external_systems": [{**_node(x), "users": sorted(users.get(x.id, ()))} for x in graph.externals],
        "exposed": [
            {"component": x.component, "via": x.via, "host": x.host, "paths": x.paths} for x in graph.exposures
        ],
    }
