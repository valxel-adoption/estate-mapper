"""C4: reduce and join. Units roll up into components (what deploys on its own), then a join in code
matches each outbound call to the component that serves it:
- gRPC: a client of service X to the component whose code implements X (not one that only carries a
  copy of the .proto, which many do);
- HTTP: by host when the URL names a component, else by route template; a URL that starts with a
  config key (`${bureau.url}/score`) is resolved from the component's config first;
- EJB: an @EJB injection, ejb-ref or JNDI lookup to the bean whose name, interfaces or JNDI name it
  uses;
- SOAP: a client to the service with that name, or by the host of its address;
- topics and queues: producers to consumers of the same destination;
- tables: components that touch the same table are flagged as sharing it.
Whatever a component reaches outside the estate becomes an external system node with evidence: a
third-party URL in code or config, a datasource, a broker or queue manager, a mail, file or
directory server, an app server's provider URL, a vendor SDK. Ingress, routes and EAR context roots
mark which components are reached from outside. Runtime facts from Discover then mark each edge
confirmed, code-only or runtime-only, including edges to external systems."""

from __future__ import annotations

import posixpath
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from urllib.parse import urlsplit

from .models import (
    Capability,
    Component,
    ComponentSummary,
    ConfigEndpoint,
    Edge,
    EdgeKind,
    EjbBean,
    Evidence,
    Exposure,
    ExternalSystem,
    ExtractCapability,
    ExtractRecord,
    RuntimeFact,
    RuntimeStatus,
    SystemGraph,
    Unit,
    UnitFacts,
)
from .validate import normalize_route

_NAME = re.compile(r"[^a-z0-9]")


def _key(name: str) -> str:
    return _NAME.sub("", name.lower())


def component_for(unit: Unit, components: list[Component]) -> Component | None:
    """The component whose root is the longest prefix of the unit's directory."""
    return _component_for_dir(unit.unit_id.split("#", 1)[0], components)


def component_for_path(path: str, components: list[Component]) -> Component | None:
    """The component a file belongs to."""
    return _component_for_dir(posixpath.dirname(path) or ".", components)


def _component_for_dir(directory: str, components: list[Component]) -> Component | None:
    best: Component | None = None
    for c in components:
        root = "" if c.root in (".", "") else c.root.rstrip("/") + "/"
        if (directory + "/").startswith(root) and (best is None or len(c.root) > len(best.root)):
            best = c
    return best


def summarize(
    repo: str,
    units: list[Unit],
    records: dict[str, ExtractRecord],
    components: list[Component],
) -> list[ComponentSummary]:
    groups: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        comp = component_for(u, components)
        groups[comp.name if comp else repo].append(u)

    summaries = []
    for name, members in sorted(groups.items()):
        s = ComponentSummary(repo=repo, component=name, units=[u.unit_id for u in members])
        terms: Counter[str] = Counter()
        caps: list[tuple[ExtractCapability, str]] = []
        for u in members:
            rec = records.get(u.cache_key)
            if rec is None:
                continue
            f = rec.facts
            s.provides_routes += f.routes
            s.provides_grpc += f.grpc_services
            s.calls += f.clients
            s.produces += [t for t in f.topics if t.direction == "produce"]
            s.consumes += [t for t in f.topics if t.direction == "consume"]
            s.tables += f.entities
            s.provides_ejb += f.ejbs
            s.provides_soap += f.soap_services
            s.sdk_uses += f.sdk_uses
            s.config_endpoints += f.config_endpoints
            s.exposures += f.exposures
            s.config_values += f.config_values
            s.rewrites += f.rewrites
            s.provides_procedures += f.procedures
            s.schedules += f.schedules
            s.flags += [u.system for u in f.sdk_uses if u.kind == "flags" and u.system not in s.flags]
            s.telemetry += [u.system for u in f.sdk_uses if u.kind == "telemetry" and u.system not in s.telemetry]
            if rec.extract is not None:
                x = rec.extract
                s.responsibilities += x.responsibilities
                s.endpoints += x.endpoints
                s.rules += x.decisions
                s.risks += x.risks
                caps += [(c, rec.model) for c in x.capabilities]
                terms.update(t.lower() for t in x.domain_terms)
        s.domain_terms = [t for t, _ in terms.most_common(20)]
        s.capabilities = merge_capabilities(f"{repo}/{name}", caps)
        summaries.append(s)
    return summaries


def _combine_access(seen: str | None, now: str) -> str:
    """read + write = both; a known access beats unknown (an ORM entity beside a SELECT)."""
    if seen is None or seen == "unknown":
        return now
    return seen if now in ("unknown", seen) else "both"


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def merge_capabilities(component: str, proposals: list[tuple[ExtractCapability, str]]) -> list[Capability]:
    """A component's capabilities: its units' proposals merged by name, uses and evidence pooled.
    shortcut: merges exact names only (after case and punctuation); a model pass to merge synonyms
    ("Place order" and "Submit an order") comes with the domain pass."""
    merged: dict[str, Capability] = {}
    for p, model in proposals:
        key = _slug(p.name)
        if not key:
            continue
        cap = merged.setdefault(
            key,
            Capability(
                id=f"{component}#{key}",
                name=p.name,
                description=p.description,
                component=component,
                source="routes" if model == "stub" else "model",
            ),
        )
        cap.uses += [u for u in p.uses if u not in cap.uses]
        cap.evidence += p.evidence
    return list(merged.values())


def attach_repo_facts(
    repo: str,
    summaries: list[ComponentSummary],
    facts: UnitFacts,
    components: list[Component],
    scope: set[str] | None = None,
) -> list[ComponentSummary]:
    """Facts from a repo's config files and descriptors go to the component whose directory holds the
    file; a file outside every component (a repo-level application.yml, an EAR's conf/) applies to
    all of the repo's components. With a scope (a run over part of a monorepo), files of components
    outside it are left alone: those components keep what an earlier run found.

    Every component in scope gets a summary, even one with no code Estate Mapper reads (a library in a
    language it doesn't parse yet), so modules that depend on it still have something to point at."""
    by_name = {s.component: s for s in summaries}
    in_scope = [c for c in components if scope is None or c.name in scope]

    def get(name: str) -> ComponentSummary:
        if name not in by_name:
            by_name[name] = ComponentSummary(repo=repo, component=name, units=[])
            summaries.append(by_name[name])
        return by_name[name]

    def owners(path: str) -> list[ComponentSummary]:
        comp = component_for_path(path, components)
        if comp is not None:
            return [get(comp.name)] if scope is None or comp.name in scope else []
        if not summaries:
            get(in_scope[0].name if len(in_scope) == 1 else repo)
        return list(summaries)

    for t in facts.topics:
        for s in owners(t.evidence.path):
            (s.produces if t.direction == "produce" else s.consumes).append(t)
    for field, dest in (
        ("routes", "provides_routes"),
        ("clients", "calls"),
        ("ejbs", "provides_ejb"),
        ("soap_services", "provides_soap"),
        ("sdk_uses", "sdk_uses"),
        ("config_endpoints", "config_endpoints"),
        ("exposures", "exposures"),
        ("config_values", "config_values"),
        ("rewrites", "rewrites"),
        ("schedules", "schedules"),
    ):
        for item in getattr(facts, field):
            path = item.evidence.path if item.evidence else ""
            for s in owners(path):
                getattr(s, dest).append(item)
    for c in in_scope:
        get(c.name)
    by_comp = {c.name: c for c in components}
    for s in summaries:
        s.provides_ejb = merge_ejbs(s.provides_ejb)
        c = by_comp.get(s.component)
        if c is not None:
            s.root, s.role, s.artifacts, s.depends_on, s.owners = c.root, c.role, c.artifacts, c.depends_on, c.owners
    return sorted(summaries, key=lambda x: x.component)


def merge_ejbs(beans: list[EjbBean]) -> list[EjbBean]:
    """One bean per name: ejb-jar.xml names a bean and its class, the class is found in code, and
    vendor descriptors add JNDI names. A class a descriptor names becomes part of that bean."""
    implemented = {b.implementation: b.name for b in beans if b.implementation}
    merged: dict[str, EjbBean] = {}
    for b in beans:
        name = implemented.get(b.name, b.name) if not b.implementation else b.name
        if name not in merged:
            merged[name] = b.model_copy(update={"name": name})
            continue
        m = merged[name]
        generic = m.kind == "session" and b.kind != "session"
        merged[name] = m.model_copy(
            update={
                "interfaces": sorted(set(m.interfaces) | set(b.interfaces)),
                "jndi": sorted(set(m.jndi) | set(b.jndi)),
                "implementation": m.implementation or b.implementation,
                "kind": b.kind if generic else m.kind,
                "evidence": b.evidence if b.implementation and not m.implementation else m.evidence,
            }
        )
    return list(merged.values())


_LOOPBACK = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "host.docker.internal"}
_INTERNAL_SUFFIXES = (".svc", ".svc.cluster.local", ".cluster.local", ".local", ".internal", ".localhost")


def is_external_host(host: str | None) -> bool:
    """A host outside the estate: a dotted name or an address, other than loopback and in-cluster
    names. A bare name ("orders") is taken to be a service inside the estate."""
    h = (host or "").lower().strip("[]")
    if not h or h in _LOOPBACK:
        return False
    return "." in h and not h.endswith(_INTERNAL_SUFFIXES)


def _host_of(target: str) -> str | None:
    if "://" not in target:
        return None
    try:
        return urlsplit(target).hostname
    except ValueError:
        return None


_EJB_SUFFIXES = ("remotehome", "localhome", "home", "remote", "local", "bean", "ejb", "impl")
_SOAP_SUFFIXES = ("webservice", "service", "endpoint", "port", "impl", "soap", "ws")


def _stem(name: str, suffixes: tuple[str, ...]) -> str:
    """The name without its conventional suffixes: TradeBeanRemote, TradeBean and Trade are one."""
    k = _key(name)
    for _ in range(3):
        for suf in suffixes:
            if k.endswith(suf) and len(k) > len(suf) + 2:
                k = k[: -len(suf)]
                break
        else:
            break
    return k


def _ejb_name(target: str) -> str:
    """The bean a reference names: "java:global/app/mod/OrderBean!com.x.Order" -> OrderBean,
    "ejb/OrderHome" -> OrderHome."""
    t = target.split("!", 1)[0]
    return t.rstrip("/").rsplit("/", 1)[-1]


def _dest_key(name: str) -> str:
    """Destinations as code and descriptors spell them: "java:comp/env/jms/Orders", "jms/Orders",
    "queue://ORDERS" and "Orders" are the same queue."""
    n = re.sub(
        r"^(java:comp/env/|java:app/|java:global/|java:module/|java:/|queue://|topic://)", "", name.strip(), flags=re.I
    )
    n = re.sub(r"^(jms|queue|topic)/", "", n, flags=re.I)
    return n.lower()


_PLACEHOLDER = re.compile(r"^\$\{([^}:]+)(?::([^}]*))?\}(.*)$")


def _expand(
    target: str, config: dict[str, ConfigEndpoint], bases: dict[str, str] | None = None
) -> tuple[str | None, str | None]:
    """A target that starts with `${key}`, with the key replaced by the URL (or the base path, such
    as "/api") its config declares. Returns (target, None), or (None, key) when no config in the
    repo gives the key a value."""
    m = _PLACEHOLDER.match(target)
    if not m:
        return target, None
    ep = config.get(m.group(1))
    if ep is not None:
        return ep.url().rstrip("/") + m.group(3), None
    if bases and m.group(1) in bases:
        return "/" + (bases[m.group(1)].strip("/") + "/" + m.group(3).lstrip("/")).strip("/"), None
    if m.group(2) and "://" in m.group(2):
        return m.group(2).rstrip("/") + m.group(3), None
    return None, m.group(1)


def _label(ep: ConfigEndpoint) -> str:
    if ep.kind == "database":
        base = f"{ep.system or 'db'}@{ep.host}"
        return f"{base}/{ep.name}".lower() if ep.name else base.lower()
    if ep.kind in ("messaging", "ejb"):
        return f"{ep.system or ep.kind}@{ep.host}".lower()
    return ep.host.lower()


def _route_matches(template: str, concrete: str) -> bool:
    a = normalize_route(template).split("/")
    b = normalize_route(concrete).split("/")
    return len(a) == len(b) and all(x == y or "{param}" in (x, y) for x, y in zip(a, b, strict=True))


def component_named(name: str, by_key: dict[str, str]) -> str | None:
    """The component a service name refers to: exactly, or as the end of a longer module name.
    None when no single one matches."""
    hk = _key(name)
    if not hk:
        return None
    if hk in by_key:
        return by_key[hk]
    matches = {v for k, v in by_key.items() if k.endswith(hk) or (len(k) >= 4 and hk.endswith(k))}
    return matches.pop() if len(matches) == 1 else None


def resolve_runtime(summaries: list[ComponentSummary], facts: Iterable[RuntimeFact]) -> list[RuntimeFact]:
    """Runtime facts name components the way observability does (a service.name such as
    "cartservice"); map each end to a mapped component. Facts with an end that matches none, or
    more than one, are left out until a later mapping makes them unambiguous."""
    idents = {f"{s.repo}/{s.component}" for s in summaries}
    by_key = {_key(s.component): f"{s.repo}/{s.component}" for s in summaries}
    out = []
    for f in facts:
        # External systems ("external:http:api.stripe.com") and inbound traffic ("external:inbound")
        # keep their ids; only component ends are mapped.
        src = f.source if f.source in idents or f.source.startswith("external:") else component_named(f.source, by_key)
        dst = f.target if f.target in idents or f.target.startswith("external:") else component_named(f.target, by_key)
        if src and dst and src != dst:
            out.append(f.model_copy(update={"source": src, "target": dst}))
    return out


def _proc_names(name: str) -> list[str]:
    """A procedure's name and its shorter forms, most qualified first: a caller may or may not name
    the schema ("app.pkg_orders.place", "pkg_orders.place"). A bare name is the last resort."""
    parts = [p.strip('[]"').lower() for p in name.split(".") if p.strip('[]"')]
    return [".".join(parts[i:]) for i in range(len(parts))]


def join(summaries: list[ComponentSummary], runtime: Iterable[RuntimeFact] = ()) -> SystemGraph:
    ident = {id(s): f"{s.repo}/{s.component}" for s in summaries}
    by_key = {_key(s.component): ident[id(s)] for s in summaries}
    runtime = list(runtime)

    grpc_providers: dict[str, set[str]] = defaultdict(set)
    ejb_providers: dict[str, set[str]] = defaultdict(set)
    soap_providers: dict[str, set[str]] = defaultdict(set)
    proc_providers: dict[str, set[str]] = defaultdict(set)
    for s in summaries:
        me = ident[id(s)]
        for p in s.provides_procedures:
            for name in _proc_names(p.name):
                proc_providers[name].add(me)
        for g in s.provides_grpc:
            grpc_providers[g.service].add(me)
        for b in s.provides_ejb:
            for name in [b.name, *b.interfaces, *(_ejb_name(j) for j in b.jndi)]:
                ejb_providers[_stem(name, _EJB_SUFFIXES)].add(me)
        for w in s.provides_soap:
            names = [w.name, w.port or "", w.interface or ""]
            if w.address:
                names.append(w.address.rstrip("/*").rsplit("/", 1)[-1])
            for name in names:
                if name:
                    soap_providers[_stem(name, _SOAP_SUFFIXES)].add(me)

    externals: dict[str, ExternalSystem] = {}

    def external(kind: EdgeKind, label: str, source: str, ev: Evidence | None) -> str:
        node_id = f"external:{kind.value}:{label}"
        node = externals.get(node_id)
        if node is None:
            first = label.split("@", 1)[-1].split(".", 1)[0].split("/", 1)[0]
            node = externals[node_id] = ExternalSystem(
                id=node_id, kind=kind, label=label, possibly=by_key.get(_key(first)) if "." in label else None
            )
        if source not in node.sources:
            node.sources.append(source)
        if ev is not None and len(node.evidence) < 10 and ev not in node.evidence:
            node.evidence.append(ev)
        return node_id

    edges: list[Edge] = []
    unresolved: list[Edge] = []

    def serves(p: ComponentSummary, method: str | None, path: str) -> bool:
        cp = p.context_path()
        return any(
            (_route_matches(r.path, path) or (cp and _route_matches(cp + r.path, path)))
            and (method in (None, r.method) or r.method == "ANY")
            for r in p.provides_routes
        )

    def route(s: ComponentSummary, me: str, method: str | None, path: str, ev: Evidence) -> set[str] | None:
        """Where a relative call lands. Its own proxy first (a dev server or nginx in front of a
        frontend), then a component whose routes match (with its context path), then a gateway or
        ingress whose prefix covers the path. None when the call was linked to an external system."""
        for rw in sorted(s.rewrites, key=lambda r: -len(r.prefix)):
            new = rw.apply(path)
            if new is None:
                continue
            if rw.host and is_external_host(rw.host):
                node = external(EdgeKind.HTTP, rw.host, "config", rw.evidence)
                link(me, {node}, EdgeKind.HTTP, f"{method or 'ANY'} {path}", [ev, rw.evidence])
                return None
            if rw.host:
                found = component_named(rw.host.split(".", 1)[0], by_key)
                if found and found != me:
                    return {found}
            path = new
            break
        direct = {ident[id(p)] for p in summaries if ident[id(p)] != me and serves(p, method, path)}
        if direct:
            return direct
        best: tuple[int, str] | None = None
        for p in summaries:
            pid = ident[id(p)]
            if pid == me:
                continue
            for rw in p.rewrites:
                if rw.host and rw.apply(path) is not None and (best is None or len(rw.prefix) > best[0]):
                    best = (len(rw.prefix), pid)
            for x in p.exposures:
                if x.via not in ("ingress", "route"):
                    continue
                # A manifest may sit with one component and route to another by service name.
                owner = component_named(x.service, by_key) if x.service else pid
                if owner is None or owner == me:
                    continue
                for xp in x.paths:
                    base = xp.rstrip("/*") or "/"
                    covers = base != "/" and (path == base or path.startswith(base + "/"))
                    if covers and (best is None or len(base) > best[0]):
                        best = (len(base), owner)
        return {best[1]} if best else set()

    def link(me: str, targets: set[str], kind: EdgeKind, detail: str, ev: list[Evidence]) -> None:
        if targets:
            edges.extend(Edge(source=me, target=t, kind=kind, detail=detail, evidence=ev) for t in sorted(targets))
        else:
            unresolved.append(Edge(source=me, target=None, kind=kind, detail=detail, evidence=ev))

    for s in summaries:
        me = ident[id(s)]
        config = {ep.key: ep for ep in s.config_endpoints}
        bases = {v.key: v.value for v in s.config_values}
        for c in s.calls:
            ev = [c.evidence]
            if c.kind == "grpc":
                providers = grpc_providers.get(c.target, set())
                if me in providers:
                    continue  # a client of its own service (a shipped stub, a health check)
                link(me, providers, EdgeKind.GRPC, c.target, ev)
                continue
            if c.kind == "procedure":
                hits: set[str] = set()
                for name in _proc_names(c.target):  # most qualified first: schema.pkg.proc, pkg.proc, proc
                    hits = proc_providers.get(name, set())
                    if hits:
                        break
                if me in hits:
                    continue  # a procedure of its own
                link(me, hits if len(hits) == 1 else set(), EdgeKind.PROCEDURE, c.target, ev)
                continue
            if c.kind == "feign":
                found = by_key.get(_key(c.target))
                link(me, {found} if found else set(), EdgeKind.HTTP, c.target, ev)
                continue
            target, missing_key = _expand(c.target, config, bases)
            if c.kind == "ejb":
                host = _host_of(target or "")
                if host and is_external_host(host):
                    system = "rmi" if (target or "").startswith("rmi:") else "app-server"
                    link(
                        me, {external(EdgeKind.EJB, f"{system}@{host}", "code", c.evidence)}, EdgeKind.EJB, c.target, ev
                    )
                else:
                    providers = ejb_providers.get(_stem(_ejb_name(c.target), _EJB_SUFFIXES), set())
                    if me in providers:
                        continue  # a bean of its own: a call inside the component
                    if not providers and _ejb_name(c.target) != c.target:
                        providers = ejb_providers.get(_key(_ejb_name(c.target)), set()) - {me}
                    link(me, providers if len(providers) == 1 else set(), EdgeKind.EJB, c.target, ev)
                continue
            kind = EdgeKind.SOAP if c.kind == "soap" else EdgeKind.HTTP
            detail = c.target if kind == EdgeKind.SOAP else f"{c.method or 'ANY'} {c.target}"
            if target is None:  # ${key} with no value in the repo's config
                unresolved.append(
                    Edge(
                        source=me, target=None, kind=kind, detail=f"{detail} (no config for {missing_key})", evidence=ev
                    )
                )
                continue
            host = _host_of(target)
            if host and is_external_host(host):
                link(me, {external(kind, host.lower(), "code", c.evidence)}, kind, detail, ev)
                continue
            if host and host.lower() in _LOOPBACK:
                continue  # calls to itself or a sidecar
            if host:
                found = component_named(host.split(".", 1)[0], by_key)
                if found and found != me:
                    link(me, {found}, kind, detail, ev)
                    continue
                if found == me:
                    continue
            if kind == EdgeKind.SOAP:
                name = target.rstrip("/").rsplit("/", 1)[-1] if "/" in target else target
                providers = soap_providers.get(_stem(name, _SOAP_SUFFIXES), set()) - {me}
                link(me, providers if len(providers) == 1 else set(), kind, detail, ev)
                continue
            if host:
                link(me, set(), kind, detail, ev)
                continue
            path = target if target.startswith("/") else "/" + target.split("/", 1)[-1]
            routed = route(s, me, c.method, path, c.evidence)
            if routed is not None:
                link(me, routed, kind, detail, ev)

    # Connections declared in config and descriptors, and vendor SDKs.
    for s in summaries:
        me = ident[id(s)]
        linked = {e.target for e in edges if e.source == me}
        config_systems = set()
        for ep in s.config_endpoints:
            kind = EdgeKind(ep.kind)
            if is_external_host(ep.host):
                node = external(kind, _label(ep), "config", ep.evidence)
                config_systems.add(ep.system or ep.kind)
                if node not in linked:
                    edges.append(Edge(source=me, target=node, kind=kind, detail=ep.key, evidence=[ep.evidence]))
                    linked.add(node)
                continue
            found = component_named(ep.host.split(".", 1)[0], by_key)
            if found == me or found in linked:
                continue
            if found:
                edges.append(
                    Edge(source=me, target=found, kind=kind, detail=f"configured: {ep.key}", evidence=[ep.evidence])
                )
                linked.add(found)
            elif ep.kind in ("http", "soap", "ejb"):
                unresolved.append(
                    Edge(source=me, target=None, kind=kind, detail=f"{ep.key} -> {ep.host}", evidence=[ep.evidence])
                )
        for use in s.sdk_uses:
            if use.kind in ("flags", "telemetry"):
                continue  # recorded on the component, not a system it talks to
            if use.system in config_systems:
                continue  # config names the actual server, which says more than the library
            kind = EdgeKind.SDK if use.kind == "sdk" else EdgeKind(use.kind)
            node = external(kind, use.system, "sdk", use.evidence)
            if node not in linked:
                edges.append(Edge(source=me, target=node, kind=kind, detail=use.system, evidence=[use.evidence]))
                linked.add(node)

    # Proxies and gateways forward traffic: an edge to each backend they route to.
    for s in summaries:
        me = ident[id(s)]
        for rw in s.rewrites:
            if not rw.host:
                continue
            detail = f"proxy {rw.prefix}"
            if is_external_host(rw.host):
                link(
                    me, {external(EdgeKind.HTTP, rw.host, "config", rw.evidence)}, EdgeKind.HTTP, detail, [rw.evidence]
                )
                continue
            found = component_named(rw.host.split(".", 1)[0], by_key)
            if found != me:
                link(me, {found} if found else set(), EdgeKind.HTTP, detail, [rw.evidence])

    # Modules built against other modules of the estate: shared libraries, by artifact name.
    artifacts: dict[str, set[str]] = defaultdict(set)
    roots: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for s in summaries:
        for a in s.artifacts:
            artifacts[f"{s.repo}|{a}" if a.startswith("dir:") else a].add(ident[id(s)])
        roots[s.repo].append((s.root, ident[id(s)]))
    for s in summaries:
        me = ident[id(s)]
        seen_dep: set[str] = set()
        for dep in s.depends_on:
            if dep.artifact.startswith("dir:"):
                d = dep.artifact[4:]
                found = artifacts.get(f"{s.repo}|{dep.artifact}", set())
                if not found:  # a library package inside a component (Bazel, Go replace)
                    holders = [(r, i) for r, i in roots[s.repo] if r == "." or d == r or d.startswith(r + "/")]
                    found = {max(holders, key=lambda h: len(h[0]))[1]} if holders else set()
            else:
                found = artifacts.get(dep.artifact, set())
                if len(found) > 1:
                    same_repo = {f for f in found if f.startswith(s.repo + "/")}
                    found = same_repo if len(same_repo) == 1 else set()
            for target in found - {me} - seen_dep:
                seen_dep.add(target)
                edges.append(
                    Edge(source=me, target=target, kind=EdgeKind.MODULE, detail=dep.artifact, evidence=[dep.evidence])
                )

    consumers: dict[str, list[tuple[str, Evidence]]] = defaultdict(list)
    for s in summaries:
        for t in s.consumes:
            consumers[_dest_key(t.name)].append((ident[id(s)], t.evidence))
    for s in summaries:
        for t in s.produces:
            for target, ev in consumers.get(_dest_key(t.name), []):
                if target != ident[id(s)]:
                    edges.append(
                        Edge(
                            source=ident[id(s)],
                            target=target,
                            kind=EdgeKind.TOPIC,
                            detail=t.name,
                            evidence=[t.evidence, ev],
                        )
                    )

    tables: dict[str, set[str]] = defaultdict(set)
    for s in summaries:
        for e in s.tables:
            tables[e.table].add(ident[id(s)])
    shared = {t: sorted(owners) for t, owners in sorted(tables.items()) if len(owners) > 1}
    access: dict[str, dict[str, str]] = defaultdict(dict)
    for s in summaries:
        for e in s.tables:
            me = ident[id(s)]
            access[e.table][me] = _combine_access(access[e.table].get(me), e.access or "unknown")

    exposures: list[Exposure] = []
    seen_exposure: set[tuple] = set()
    for s in summaries:
        for x in s.exposures:
            comp = component_named(x.service, by_key) if x.service else ident[id(s)]
            if x.service and comp is None:
                continue  # routes to a service that isn't mapped (yet)
            key = (comp, x.via, x.host, tuple(x.paths))
            if key not in seen_exposure:
                seen_exposure.add(key)
                exposures.append(x.model_copy(update={"component": comp}))

    inbound = [r for r in runtime if r.source == "external:inbound"]
    for r in inbound:
        key = (r.target, "runtime", None, (r.detail,))
        if key not in seen_exposure:
            seen_exposure.add(key)
            exposures.append(Exposure(via="runtime", component=r.target, paths=[r.detail]))
    facts = [_same_external(r, externals) for r in runtime if r.source != "external:inbound"]
    for r in facts:
        if r.target.startswith("external:") and r.target not in externals:
            kind_text, _, label = r.target[len("external:") :].partition(":")
            kind = EdgeKind(kind_text) if kind_text in EdgeKind._value2member_map_ else EdgeKind.HTTP
            externals[r.target] = ExternalSystem(id=r.target, kind=kind, label=label or r.target, sources=["runtime"])
        elif r.target in externals and "runtime" not in externals[r.target].sources:
            externals[r.target].sources.append("runtime")

    edges = _dedupe(edges)
    _reconcile(edges, facts)
    return SystemGraph(
        components=summaries,
        edges=edges,
        shared_tables=shared,
        table_access={t: dict(sorted(c.items())) for t, c in sorted(access.items())},
        unresolved_calls=_dedupe(unresolved),
        externals=sorted(externals.values(), key=lambda x: x.id),
        exposures=exposures,
    )


def _host_part(label: str) -> str:
    return label.split("@", 1)[-1].split("/", 1)[0].lower()


def _same_external(fact: RuntimeFact, externals: dict[str, ExternalSystem]) -> RuntimeFact:
    """Traces name an external system by what they see: a SOAP endpoint is plain HTTP to them, and a
    database span may not carry the database's name. When the id isn't known but exactly one
    external system has the same host, the fact is about that one."""
    if not fact.target.startswith("external:") or fact.target in externals:
        return fact
    host = _host_part(fact.target.split(":", 2)[-1])
    same = [x.id for x in externals.values() if _host_part(x.label) == host]
    return fact.model_copy(update={"target": same[0]}) if len(same) == 1 else fact


def _dedupe(edges: list[Edge]) -> list[Edge]:
    merged: dict[tuple[str, str | None, EdgeKind, str], Edge] = {}
    for e in edges:
        k = (e.source, e.target, e.kind, e.detail)
        if k in merged:
            merged[k].evidence += [ev for ev in e.evidence if ev not in merged[k].evidence]
        else:
            merged[k] = e.model_copy(deep=True)
    return list(merged.values())


def _reconcile(edges: list[Edge], runtime: list[RuntimeFact]) -> None:
    """Mark each code edge against what was seen at runtime, and add edges seen only at runtime."""
    if not runtime:
        return
    observed_kinds = {r.kind for r in runtime}
    seen: dict[tuple[str, str, EdgeKind], RuntimeFact] = {(r.source, r.target, r.kind): r for r in runtime}
    # An external system is confirmed by any traffic to it: config may call it SOAP, traces HTTP.
    for r in runtime:
        if r.target.startswith("external:"):
            for e in edges:
                if e.source == r.source and e.target == r.target and e.kind != r.kind:
                    seen.setdefault((e.source, e.target, e.kind), r)
    matched: set[tuple[str, str, EdgeKind]] = set()
    for e in edges:
        if e.target is None:
            continue
        k = (e.source, e.target, e.kind)
        if k in seen:
            e.runtime = RuntimeStatus.CONFIRMED
            e.calls_per_min = seen[k].calls_per_min
            matched.add(k)
        elif e.kind in observed_kinds:
            e.runtime = RuntimeStatus.CODE_ONLY
    matched_pairs = {(s, t) for s, t, _ in matched}
    for k, r in seen.items():
        if k not in matched and not (r.target.startswith("external:") and (r.source, r.target) in matched_pairs):
            edges.append(
                Edge(
                    source=r.source,
                    target=r.target,
                    kind=r.kind,
                    detail=r.detail,
                    runtime=RuntimeStatus.RUNTIME_ONLY,
                    calls_per_min=r.calls_per_min,
                )
            )


def unit_directory(unit_id: str) -> str:
    return posixpath.normpath(unit_id.split("#", 1)[0])
