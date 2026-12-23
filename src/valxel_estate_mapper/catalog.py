"""Draft the domain catalog from the estate graph.

The estate graph records what the code does; the catalog adds what people decide: which domain a
component belongs to, what it is for, which of its interfaces are public, its data class and SLOs.
This module drafts both files a domain owner reviews:

- the domain map entry (`domains/<id>.yaml` in estate-governance): the domain's repos, components,
  and the domains it depends on or serves;
- the domain catalog (`catalog.yaml` in the domain's governance repo): one entry per component, with
  the facts Estate Mapper found and empty fields for the decisions only an owner can make.

Domains come from the organization a repo sits in (one organization per domain), with an optional
enterprise prefix stripped. In a monorepo, where one repo holds several domains, overrides place
components by path ("acme/platform/services/payments/**": "payments"), and owners_as_domains takes
each component's domain from the team CODEOWNERS gives its directory. A redraft
keeps everything an owner wrote. An approved entry stays approved while its interfaces, calls and
tables are unchanged; when they change it becomes `changed`, with the differences listed, until an
owner approves it again.

Each entry also lists the external systems the component reaches (third-party APIs, databases,
queue managers, mail, file and directory servers, vendor SDKs) and how it is exposed outside the
estate. Owners record a `test_double` for each external dependency (sandbox, stub or contract): the
readiness check asks for one before the tool changes code that reaches that system."""

from __future__ import annotations

import fnmatch
import re
from typing import Any
from urllib.parse import urlsplit

from .models import ComponentSummary, EdgeKind, RepoSnapshot, SystemGraph
from .reduce import _SOAP_SUFFIXES, _ejb_name, _route_matches, _stem
from .store import Store

UNASSIGNED = "unassigned"
# Fields only an owner fills or changes; a redraft never overwrites them.
OWNER_FIELDS = ("status", "approved_by", "summary", "data_class", "slo", "notes")


def domain_of(repo: str, prefix: str = "", overrides: dict[str, str] | None = None) -> str:
    """ "acme-payments/ledger" -> "payments" with prefix "acme-"; a local repo with no organization
    is unassigned unless an override names its domain."""
    if overrides and repo in overrides:
        return overrides[repo]
    if "/" not in repo:
        return UNASSIGNED
    org = repo.split("/", 1)[0]
    return org[len(prefix) :] if prefix and org.startswith(prefix) and len(org) > len(prefix) else org


def domain_for(
    s: ComponentSummary,
    prefix: str = "",
    overrides: dict[str, str] | None = None,
    owners_as_domains: bool = False,
) -> str:
    """A component's domain, most specific first: an override naming the component, then the
    longest override glob covering its directory ("repo/path/**"), then its CODEOWNERS team (when
    asked), then the repo or its organization."""
    ident = f"{s.repo}/{s.component}"
    location = f"{s.repo}/{s.root}" if s.root not in (".", "") else s.repo
    if overrides:
        if ident in overrides:
            return overrides[ident]
        globs = [k for k in overrides if k.startswith(s.repo + "/") and k != s.repo]
        for k in sorted(globs, key=len, reverse=True):
            base = k.removesuffix("/**").removesuffix("/*")
            if fnmatch.fnmatch(location, k) or location == base or location.startswith(base + "/"):
                return overrides[k]
    if owners_as_domains:
        team = next((o for o in s.owners if o.startswith("@") and "/" in o), None)
        if team:
            return re.sub(r"(^team[-_]|[-_]team$)", "", team.split("/", 1)[1].lower())
    return domain_of(s.repo, prefix, overrides)


def _ident(s: ComponentSummary) -> str:
    return f"{s.repo}/{s.component}"


def _ev(ev: Any) -> str:
    return f"{ev.path}:{ev.line}"


def _call_path(detail: str) -> tuple[str | None, str]:
    method, _, target = detail.partition(" ")
    if "://" in target:
        target = urlsplit(target).path or "/"
    return (None if method == "ANY" else method), target


def _provides(s: ComponentSummary, snap: RepoSnapshot, graph: SystemGraph, domain: dict[str, str]) -> list[dict]:
    me = _ident(s)
    incoming = [e for e in graph.edges if e.target == me]
    declared_routes = set(snap.declared.routes)
    declared_grpc = set(snap.declared.grpc)
    items = []

    def visibility(consumers: list[str]) -> str:
        if not consumers:
            return "no_known_consumer"
        return "public" if any(domain[c] != domain[me] for c in consumers) else "internal"

    for r in s.provides_routes:
        consumers = sorted(
            {
                e.source
                for e in incoming
                if e.kind == EdgeKind.HTTP
                and _route_matches(r.path, _call_path(e.detail)[1])
                and _call_path(e.detail)[0] in (None, r.method)
            }
        )
        name = f"{r.method} {r.path}"
        declared = name in declared_routes or any(_route_matches(d.split(" ", 1)[1], r.path) for d in declared_routes)
        item = _iface("http", name, declared, consumers, visibility(consumers), r.evidence)
        purpose = next((e.purpose for e in s.endpoints if _route_matches(e.path, r.path)), None)
        item |= {"purpose": purpose, "auth": r.auth, "tested": name in s.tested_routes}
        items.append(item)
    for g in s.provides_grpc:
        consumers = sorted({e.source for e in incoming if e.kind == EdgeKind.GRPC and e.detail == g.service})
        items.append(
            _iface("grpc", g.service, g.service in declared_grpc, consumers, visibility(consumers), g.evidence)
        )
    for b in s.provides_ejb:
        if b.kind in ("message-driven", "entity"):
            continue  # MDBs are reached through their queue; entity beans through their callers
        names = {b.name, *b.interfaces}
        consumers = sorted({e.source for e in incoming if e.kind == EdgeKind.EJB and _ejb_target(e.detail) & names})
        # A remote or local business interface is the bean's declared contract.
        items.append(_iface("ejb", b.name, bool(b.interfaces), consumers, visibility(consumers), b.evidence))
    declared_soap = {_stem(n, _SOAP_SUFFIXES) for n in snap.declared.soap}
    soap_in = [e for e in incoming if e.kind == EdgeKind.SOAP]
    for w in s.provides_soap:
        stems = {_stem(n, _SOAP_SUFFIXES) for n in (w.name, w.port or "", w.interface or "") if n}
        matched = {e.source for e in soap_in if _stem(_soap_target(e.detail), _SOAP_SUFFIXES) in stems}
        if len(s.provides_soap) == 1:  # a client that found this component by host means this service
            matched |= {e.source for e in soap_in}
        consumers = sorted(matched)
        declared = bool(stems & declared_soap)
        items.append(_iface("soap", w.name, declared, consumers, visibility(consumers), w.evidence))
    for t in s.produces:
        consumers = sorted(
            {e.target for e in graph.edges if e.source == me and e.kind == EdgeKind.TOPIC and e.detail == t.name}
        )
        # Topic contracts (AsyncAPI, schema registry) aren't read yet, so a topic is never "declared".
        items.append(_iface("topic", t.name, False, consumers, visibility(consumers), t.evidence))
    seen, out = set(), []
    for i in items:
        if (i["kind"], i["name"]) not in seen:
            seen.add((i["kind"], i["name"]))
            out.append(i)
    return out


def _ejb_target(detail: str) -> set[str]:
    name = _ejb_name(detail)
    return {name, name.removesuffix("Home"), name.removesuffix("Remote"), name.removesuffix("Local")}


def _soap_target(detail: str) -> str:
    return detail.rstrip("/").rsplit("/", 1)[-1] if "/" in detail else detail


def _iface(kind: str, name: str, declared: bool, consumers: list[str], visibility: str, ev: Any) -> dict:
    return {
        "kind": kind,
        "name": name,
        "declared": declared,
        "visibility": visibility,
        "consumers": consumers,
        "evidence": _ev(ev),
    }


def _entry(s: ComponentSummary, snap: RepoSnapshot, graph: SystemGraph, domain: dict[str, str]) -> dict:
    me = _ident(s)
    consumes = [
        {
            "kind": e.kind.value,
            "name": e.detail,
            "provider": e.target,
            "provider_domain": domain.get(e.target or "", UNASSIGNED),
            "runtime": e.runtime.value,
        }
        for e in graph.edges
        if e.source == me and e.kind != EdgeKind.TOPIC
    ] + [
        {
            "kind": "topic",
            "name": e.detail,
            "provider": e.source,
            "provider_domain": domain.get(e.source, UNASSIGNED),
            "runtime": e.runtime.value,
        }
        for e in graph.edges
        if e.target == me and e.kind == EdgeKind.TOPIC
    ]
    tables = sorted({t.table for t in s.tables})
    externals = {}
    for e in graph.edges:
        if e.source == me and e.target and e.target.startswith("external:") and e.target not in externals:
            externals[e.target] = {
                "id": e.target,
                "kind": e.kind.value,
                "via": e.detail,
                "evidence": _ev(e.evidence[0]) if e.evidence else None,
                "runtime": e.runtime.value,
                "test_double": None,  # owners: sandbox, stub or contract
            }
    exposed = [{"via": x.via, "host": x.host, "paths": x.paths} for x in graph.exposures if x.component == me]
    return {
        "id": me,
        "status": "draft",
        "approved_by": None,
        "summary": None,
        "data_class": None,
        "slo": None,
        "owners": list(s.owners or snap.owners),
        "role": s.role,
        "commit": snap.component_commits.get(s.component, snap.commit),
        "responsibilities": [{"text": c.text, "evidence": _ev(c.evidence[0])} for c in s.responsibilities][:20],
        "domain_terms": s.domain_terms[:10],
        "provides": _provides(s, snap, graph, domain),
        "consumes": sorted(consumes, key=lambda c: (c["kind"], c["name"])),
        "tables": [{"name": t, "shared_with": [c for c in graph.shared_tables.get(t, []) if c != me]} for t in tables],
        "external_dependencies": sorted(externals.values(), key=lambda x: x["id"]),
        "exposed": exposed,
        "capabilities": [
            {
                "id": c.id,
                "name": c.name,
                "description": c.description,
                "uses": c.uses,
                "source": c.source,
                "status": "draft",
                "evidence": _ev(c.evidence[0]) if c.evidence else None,
            }
            for c in s.capabilities
        ],
        "rules": [
            {
                "text": c.text,
                "label": "observed",
                "commit": snap.component_commits.get(s.component, snap.commit),
                "evidence": _ev(c.evidence[0]),
                "sources": [{"path": ev.path, "line": ev.line} for ev in c.evidence],
            }
            for c in s.rules
        ],
        "risks": [{"text": c.text, "evidence": _ev(c.evidence[0])} for c in s.risks][:40],
        "table_access": {t: graph.table_access.get(t, {}).get(me, "unknown") for t in tables},
        "schedules": [{"name": x.name, "trigger": x.trigger, "evidence": _ev(x.evidence)} for x in s.schedules],
        "delivery": {"flags": s.flags, "telemetry": s.telemetry, "tested_routes": len(s.tested_routes)},
    }


def _fingerprint(entry: dict) -> set[str]:
    return (
        {f"provides {i['kind']} {i['name']}" for i in entry.get("provides", [])}
        | {f"consumes {c['kind']} {c['name']} from {c['provider']}" for c in entry.get("consumes", [])}
        | {f"table {t['name']}" for t in entry.get("tables", [])}
        | {f"external {x['id']}" for x in entry.get("external_dependencies", [])}
        | {
            f"exposed {x['via']} {x.get('host') or '-'} {','.join(x.get('paths') or [])}"
            for x in entry.get("exposed", [])
        }
    )


def _merge(new: dict, old: dict) -> dict:
    merged = dict(new)
    for f in OWNER_FIELDS:
        if old.get(f) is not None:
            merged[f] = old[f]
    if old.get("owners"):
        merged["owners"] = old["owners"]
    doubles = {x.get("id"): x.get("test_double") for x in old.get("external_dependencies", []) if x.get("test_double")}
    for x in merged.get("external_dependencies", []):
        x["test_double"] = doubles.get(x["id"], x.get("test_double"))
    merged["capabilities"] = _merge_capabilities(new.get("capabilities", []), old.get("capabilities", []))
    for k, v in old.items():  # fields an owner added that this module doesn't know about
        if k not in merged:
            merged[k] = v
    # The domain owns its copy, including edits and explicit deletions. Show the complete
    # current observation separately, even when the last rule disappeared.
    merged.pop("observed_rules", None)
    merged.pop("rule_test_checks", None)
    if "rules" in old:
        if not isinstance(old["rules"], list) or any(
            not isinstance(rule, dict) or not isinstance(rule.get("text"), str) for rule in old["rules"]
        ):
            raise ValueError(f"{old['id']}: expected catalog rules with text")
        merged["rules"] = [{"label": "observed", "commit": old.get("commit"), **rule} for rule in old["rules"]]
        if merged["rules"] != new["rules"]:
            merged["observed_rules"] = new["rules"]
    added = sorted(_fingerprint(new) - _fingerprint(old))
    removed = sorted(_fingerprint(old) - _fingerprint(new))
    merged.pop("changes", None)
    if added or removed:
        if old.get("status") in ("approved", "changed"):
            merged["status"] = "changed"
        merged["changes"] = [f"+ {a}" for a in added] + [f"- {r}" for r in removed]
    return merged


def _check_rule_tests(entry: dict, snap: RepoSnapshot, component: str) -> None:
    """Owners link tests. A tracked file says nothing about the assertions or their result."""
    known = set((snap.test_paths or {}).get(component, []))
    checks = []
    for rule in entry["rules"]:
        paths = rule.get("tests", [])
        if not isinstance(paths, list) or any(not isinstance(p, str) or not p.strip() for p in paths):
            raise ValueError(f"{entry['id']}: rule tests must be a list of test file paths")
        for path in paths:
            status = "unknown" if snap.test_paths is None else "present" if path in known else "missing"
            checks.append({"rule": rule["text"], "path": path, "commit": snap.commit, "status": status})
    if checks:
        entry["rule_test_checks"] = checks


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def _merge_capabilities(new: list[dict], old: list[dict]) -> list[dict]:
    """Owners' edits to capabilities survive a redraft. A capability an owner approved keeps its name,
    description and status, and becomes `changed` when what realises it (`uses`) changes. One an
    owner added by hand (`source: owner`) stays; one an owner removed (`status: removed`) stays
    removed; an approved one the code no longer shows stays, marked `changed` for the owner."""
    previous = {c.get("id"): c for c in old if c.get("id")}
    out = []
    for c in new:
        before = previous.pop(c["id"], None)
        if before is None:
            out.append(c)
            continue
        merged = dict(c)
        for f in ("name", "description", "status", "approved_by", "value", "data_class"):
            if before.get(f) is not None:
                merged[f] = before[f]
        if before.get("status") == "approved" and sorted(before.get("uses", [])) != sorted(c.get("uses", [])):
            merged["status"] = "changed"
        out.append(merged)
    for c in previous.values():
        if c.get("source") == "owner" or c.get("status") == "removed":
            out.append(c)
        elif c.get("status") in ("approved", "changed"):  # an owner's approval is never dropped silently
            out.append({**c, "status": "changed", "note": "no longer proposed from the code"})
    return out


def draft(
    store: Store,
    *,
    prefix: str = "",
    overrides: dict[str, str] | None = None,
    existing: dict[str, dict] | None = None,
    owners_as_domains: bool = False,
    composites: dict[str, list[dict]] | None = None,
) -> dict[str, Any]:
    """Draft every domain's map entry and catalog. `existing` holds catalogs already in the
    governance repos, by domain id, so a redraft keeps owners' work."""
    from .queries import estate_graph

    graph = estate_graph(store)
    snaps = {s.repo: s for s in store.snapshots()}
    components = {_ident(c): c for c in graph.components}
    domain = {_ident(c): domain_for(c, prefix, overrides, owners_as_domains) for c in graph.components}

    domains: dict[str, dict] = {}
    catalogs: dict[str, dict] = {}
    for c in graph.components:
        d = domain[_ident(c)]
        snap = snaps[c.repo]
        dm = domains.setdefault(
            d,
            {
                "id": d,
                "org": c.repo.split("/", 1)[0] if "/" in c.repo else None,
                "level": "L0",  # Estate Mapper never raises a domain: its owner sets the level in the tool
                "repos": {},
                "components": [],
                "depends_on": {},
                "used_by": {},
                "external_systems": {},
            },
        )
        dm["repos"][c.repo] = snap.commit
        dm["components"].append(_ident(c))
        catalogs.setdefault(
            d, {"domain": d, "built_from": graph.built_at.isoformat() if graph.built_at else None, "components": []}
        )
        catalogs[d]["components"].append(_entry(c, snap, graph, domain))

    for e in graph.edges:
        if e.target is None:
            continue
        if e.target.startswith("external:"):
            d = domain.get(e.source)
            if d:
                domains[d]["external_systems"][e.target] = domains[d]["external_systems"].get(e.target, 0) + 1
            continue
        # A dependency runs from the caller to the provider; for a topic, from consumer to producer.
        caller, provider = (e.target, e.source) if e.kind == EdgeKind.TOPIC else (e.source, e.target)
        src, dst = domain.get(caller), domain.get(provider)
        if src and dst and src != dst:
            domains[src]["depends_on"][dst] = domains[src]["depends_on"].get(dst, 0) + 1
            domains[dst]["used_by"][src] = domains[dst]["used_by"].get(src, 0) + 1

    for d, cat in catalogs.items():
        prior = (existing or {}).get(d) or {}
        if prior.get("domain", d) != d:
            raise ValueError(f"Existing catalog belongs to a different domain than {d}")
        items = prior.get("components", [])
        if not isinstance(items, list) or any(
            not isinstance(e, dict) or not isinstance(e.get("id"), str) for e in items
        ):
            raise ValueError(f"Invalid components in existing catalog for {d}")
        old = {e["id"]: e for e in items}
        if len(old) != len(items):
            raise ValueError(f"Duplicate component in existing catalog for {d}")
        merged = [_merge(e, old[e["id"]]) if e["id"] in old else e for e in cat["components"]]
        for entry in merged:
            summary = components[entry["id"]]
            _check_rule_tests(entry, snaps[summary.repo], summary.component)
        for gone_id, gone in old.items():
            if gone_id not in {e["id"] for e in merged}:
                merged.append({**gone, "status": "removed", "changes": ["- no longer in the estate graph"]})
        cat["components"] = merged
        new_caps = [
            {"id": f"{d}#{_slug(c['name'])}", **c} for c in (composites or {}).get(d, [])
        ]  # capabilities spanning components (compose.py), kept through redrafts like any entry
        old_caps = ((existing or {}).get(d) or {}).get("capabilities", [])
        if new_caps or old_caps:
            cat["capabilities"] = _merge_capabilities(new_caps, old_caps) if composites is not None else old_caps
        cat["summary"] = {
            status: sum(1 for e in merged if e["status"] == status)
            for status in ("draft", "changed", "approved", "removed")
            if any(e["status"] == status for e in merged)
        }

    from .levels import level_report

    supports = level_report(store, None, prefix, overrides, owners_as_domains)["domains"]
    for d, dm in domains.items():
        # The highest level the mapped record supports: evidence for the owner choosing a level.
        dm["record_supports"] = (supports.get(d) or {}).get("record_supports")
        dm["repos"] = [{"repo": r, "commit": c} for r, c in sorted(dm["repos"].items())]
        dm["components"] = sorted(dm["components"])
        dm["depends_on"] = dict(sorted(dm["depends_on"].items()))
        dm["used_by"] = dict(sorted(dm["used_by"].items()))
        dm["external_systems"] = dict(sorted(dm["external_systems"].items()))
    return {"domains": dict(sorted(domains.items())), "catalogs": dict(sorted(catalogs.items()))}
