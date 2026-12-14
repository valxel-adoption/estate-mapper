"""Config files and deployment descriptors: where legacy estates declare what they connect to.

- Java EE descriptors: ejb-jar.xml (beans, MDB destinations, EJB references), application.xml
  (web modules and their context roots), web.xml (servlet mappings, EJB references, env entries),
  sun-jaxws.xml endpoints, WebLogic and JBoss bean descriptors (JNDI names).
- Spring XML: JAX-WS clients and endpoints (CXF), remoting proxies, JMS templates and listener
  containers, and every bean property that holds a connection (datasource URLs, broker URLs,
  hosts). Camel and Mule routes in XML.
- App-server resources: Tomcat server.xml and context.xml, JBoss datasources, WebLogic JDBC
  modules.
- WSDL files: the services they describe and their SOAP addresses.
- Spring application and bootstrap YAML and properties (with profiles), other .properties under
  resource and config directories, .env templates, Helm values, and Kubernetes manifests: Ingress
  and Route exposure, ConfigMap data and container environment.

Values are reduced to the system they name (see endpoints.py); nothing else is kept. Files under
test directories, and profiles for local development and tests, are skipped. XML is parsed with
defusedxml, since these files come from customer repositories."""

from __future__ import annotations

import json
import posixpath
import re

import yaml
from defusedxml import ElementTree as SafeET

from ..models import (
    Client,
    ConfigValue,
    EjbBean,
    Evidence,
    Exposure,
    Rewrite,
    Route,
    Schedule,
    SoapService,
    Topic,
    UnitFacts,
)
from ..planner import is_test_path
from .endpoints import LOOPBACK, ado_endpoint, camel, endpoint_from
from .frontend import base_value, frontend_facts, is_frontend_config

MAX_BYTES = 500_000
SKIP_PROFILES = {
    "dev", "development", "local", "test", "tests", "ci", "it", "e2e", "docker", "h2", "mock", "embedded", "unittest",
}  # fmt: skip
_PROFILE = re.compile(
    r"^(?:(?:application|bootstrap|values|config)[-_.]([\w-]+)\.(?:ya?ml|properties)|appsettings\.([\w-]+)\.json|"
    r"(?:web|app)\.([\w-]+)\.config)$",
    re.I,
)
_DOTNET_JSON = re.compile(r"^appsettings(?:\.[\w-]+)?\.json$", re.I)
_DOTNET_XML = re.compile(r"^(?:web|app)(?:\.[\w-]+)?\.config$", re.I)
_ENV_TEMPLATE = re.compile(r"^\.env\.(example|sample|template|dist|defaults)$", re.I)
_XML_KINDS = re.compile(
    rb"<(?:\w+:)?(ejb-jar|application|web-app|beans|camelContext|routes|mule|weblogic-ejb-jar|jboss|jboss-ejb3|"
    rb"Server|Context|datasources|server|jdbc-data-source|endpoints|definitions)[\s>]"
)
_K8S_DIRS = (
    "k8s",
    "kube",
    "kubernetes",
    "deploy",
    "deployment",
    "deployments",
    "manifests",
    "helm",
    "charts",
    "openshift",
)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _simple(name: str | None) -> str:
    return (name or "").strip().rsplit(".", 1)[-1]


def _line(source: str, needle: str) -> int:
    i = source.find(needle) if needle else -1
    return 1 if i < 0 else source.count("\n", 0, i) + 1


def _ev(path: str, source: str, needle: str, quote: str | None = None) -> Evidence:
    """Evidence for a config fact. The quote is the key or element, never the value."""
    return Evidence(path=path, line=_line(source, needle), quote=(quote or needle)[:120] or None)


def profile_of(path: str) -> str | None:
    m = _PROFILE.match(posixpath.basename(path))
    found = m and next((g for g in m.groups() if g), None)
    return found.lower() if found else None


_BUILD_TOOLING = {".mvn", ".gradle", "gradle", ".github", ".circleci", ".gitlab", ".buildkite", ".idea", ".vscode"}


def _secret(name: str) -> bool:
    """Files that hold secrets are never read, even for host names. (A frontend's `.env` is read
    for its public, browser-bound keys only; see frontend.py.)"""
    return (
        "secret" in name or "credential" in name or name.endswith((".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"))
    )


def is_config_file(path: str) -> bool:
    lower = path.lower()
    name = posixpath.basename(lower)
    if is_test_path(path) or "/src/test/" in f"/{lower}" or _secret(name):
        return False
    if any(part in _BUILD_TOOLING for part in lower.split("/")[:-1]):
        return False  # build tool wrappers and CI: they fetch dependencies, the app never calls them
    if profile_of(path) in SKIP_PROFILES:
        return False
    if is_frontend_config(path):
        return True
    if name.startswith(".env") and not _ENV_TEMPLATE.match(name):
        return False  # .env.local, .env.development, ...
    if name.endswith((".xml", ".wsdl")) or _DOTNET_JSON.match(name) or _DOTNET_XML.match(name):
        return True
    if _CRONTAB.match(name) or "/cron.d/" in f"/{lower}":
        return True
    if _ENV_TEMPLATE.match(name):
        return True
    if name.endswith(".properties"):
        return not name.startswith(("messages", "validationmessages", "log4j", "logging", "i18n"))
    if name.endswith((".yml", ".yaml")):
        if name in ("chart.yaml", "chart.lock", "requirements.yaml", ".gitlab-ci.yml", "mkdocs.yml"):
            return False  # chart metadata and tooling: links to homepages and icons, not connections
        if name.startswith(("application", "bootstrap", "values")):
            return True
        parts = lower.split("/")[:-1]
        return any(p in _K8S_DIRS for p in parts) and "templates" not in parts
    return False


def config_facts(path: str, raw: bytes) -> UnitFacts:
    if len(raw) > MAX_BYTES:
        return UnitFacts()
    lower = path.lower()
    source = raw.decode("utf-8", "replace")
    try:
        if is_frontend_config(path):
            return frontend_facts(path, source)
        if _CRONTAB.match(posixpath.basename(lower)) or "/cron.d/" in f"/{lower}":
            return _crontab(path, source)
        if _DOTNET_JSON.match(posixpath.basename(lower)):
            return _appsettings(path, source)
        if _DOTNET_XML.match(posixpath.basename(lower)):
            return _dotnet_config(path, source)
        if lower.endswith(".wsdl") or (lower.endswith(".xml") and _XML_KINDS.search(raw[:5000])):
            return _xml(path, source)
        if lower.endswith((".yml", ".yaml")):
            return _yaml(path, source)
        if lower.endswith(".properties") or _ENV_TEMPLATE.match(posixpath.basename(lower)):
            return _flat(path, source, _properties(source))
    except Exception:  # a malformed file yields no facts, never a failed job
        return UnitFacts()
    return UnitFacts()


# --- crontab ---------------------------------------------------------------------------------------

_CRONTAB = re.compile(r"^(crontab|[\w.-]+\.cron|[\w.-]+\.crontab)$", re.I)
_CRON_LINE = re.compile(r"^\s*((?:@\w+)|(?:\S+\s+){4}\S+)\s+(.+)$")


def _crontab(path: str, source: str) -> UnitFacts:
    """Each crontab line: its schedule, and the command as the job's name. (A /etc/cron.d line has a
    user field before the command; it is kept as part of the name.)"""
    facts = UnitFacts()
    for i, line in enumerate(source.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#") or re.match(r"^\s*\w+=", line):
            continue
        if m := _CRON_LINE.match(line):
            facts.schedules.append(
                Schedule(
                    name=m.group(2).strip()[:120],
                    trigger=f"cron {m.group(1)}",
                    evidence=Evidence(path=path, line=i, quote=line.strip()[:160]),
                )
            )
    return facts


# --- .NET: appsettings.json, web.config and app.config -----------------------------------------------


def _appsettings(path: str, source: str) -> UnitFacts:
    """ASP.NET Core settings: connection strings, and URLs anywhere else in the file. Keys are written
    the way .NET code reads them ("Services:Inventory")."""
    facts = UnitFacts()
    doc = json.loads(source)
    if not isinstance(doc, dict):
        return facts
    profile = profile_of(path)
    for key, value in _flatten(doc).items():
        dotnet_key = key.replace(".", ":")
        last = key.rsplit(".", 1)[-1]
        ev = _ev(path, source, f'"{last}"', dotnet_key)
        if key.lower().startswith("connectionstrings."):
            if ep := ado_endpoint(dotnet_key, value, ev, profile):
                facts.config_endpoints.append(ep)
            continue
        base_value(dotnet_key, value, ev, facts, profile)
    return facts


def _dotnet_config(path: str, source: str) -> UnitFacts:
    """.NET Framework config: connectionStrings, appSettings, and WCF client endpoints. A service's own
    WCF endpoints (system.serviceModel/services) are where it listens, so they are skipped."""
    facts = UnitFacts()
    root = SafeET.fromstring(source.encode("utf-8"), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    if _local(root.tag) != "configuration":
        return facts
    profile = profile_of(path)
    for section in root:
        tag = _local(section.tag)
        if tag == "connectionStrings":
            for add in section:
                name, value = add.get("name"), add.get("connectionString")
                if _local(add.tag) == "add" and name and value:
                    ev = _ev(path, source, f'name="{name}"', name)
                    if ep := ado_endpoint(name, value, ev, profile, add.get("providerName")):
                        facts.config_endpoints.append(ep)
        elif tag == "appSettings":
            for add in section:
                key, value = add.get("key"), add.get("value")
                if _local(add.tag) == "add" and key and value:
                    base_value(key, value, _ev(path, source, f'key="{key}"', key), facts, profile)
        elif tag == "system.serviceModel":
            for client in (c for c in section if _local(c.tag) == "client"):
                for ep_el in client:
                    address, contract = ep_el.get("address"), ep_el.get("contract") or ""
                    key = ep_el.get("name") or contract
                    if _local(ep_el.tag) != "endpoint" or not address:
                        continue
                    ev = _ev(path, source, f'address="{address}"', key)
                    if ep := endpoint_from(key, address, ev, profile):
                        facts.config_endpoints.append(
                            ep.model_copy(update={"kind": "soap"}) if ep.kind == "http" else ep
                        )
    return facts


# --- YAML, properties, .env -----------------------------------------------------------------------


def _flatten(node: object, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    if isinstance(node, dict):
        for k, v in node.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            if isinstance(v, dict) and "name" in v and "value" in v:  # env lists: - name: X / value: Y
                out[str(v["name"])] = v["value"]
            else:
                out.update(_flatten(v, f"{prefix}[{i}]"))
    elif node is not None:
        out[prefix] = node
    return out


def _properties(source: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in source.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        m = re.match(r"^(?:export\s+)?([^=:\s]+)\s*[=:]\s*(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).strip().strip("\"'")
    return out


_INBOUND_KEYS = ("ingress", "server.", "management.server", "route.", "service.")


_CONTEXT_PATH_KEYS = {
    "server.servlet.context-path",
    "server.servlet.contextpath",
    "server.context-path",
    "server.contextpath",
    "quarkus.http.root-path",
    "micronaut.server.context-path",
    "server.servlet-path",
}
_GATEWAY_KEY = re.compile(r"^spring\.cloud\.gateway(?:\.[\w.-]+)?\.routes\[(\d+)\]\.(.+)$", re.I)
_ZUUL_KEY = re.compile(r"^zuul\.routes\.([\w-]+)\.(path|url|serviceid|service-id|strip-prefix|stripprefix)$", re.I)


def _flat(path: str, source: str, values: dict[str, object], profile: str | None = None) -> UnitFacts:
    facts = UnitFacts()
    profile = profile or profile_of(path)
    gateway: dict[str, dict[str, list[str]]] = {}
    zuul: dict[str, dict[str, str]] = {}
    for key, value in values.items():
        low = key.lower()
        last = key.rsplit(".", 1)[-1].split("[", 1)[0]
        if low in _CONTEXT_PATH_KEYS and isinstance(value, str) and value.startswith("/"):
            facts.config_values.append(
                ConfigValue(key="context-path", value=value, evidence=_ev(path, source, last, key))
            )
            continue
        if m := _GATEWAY_KEY.match(key):
            gateway.setdefault(m.group(1), {}).setdefault(m.group(2).lower(), []).append(str(value))
            continue
        if m := _ZUUL_KEY.match(key):
            zuul.setdefault(m.group(1), {})[m.group(2).lower().replace("-", "")] = str(value)
            continue
        if low.startswith(_INBOUND_KEYS):
            continue  # where this service listens or is published, not what it connects to
        base_value(key, value, _ev(path, source, last, key), facts, profile)
    facts.rewrites += _gateway_routes(path, source, gateway) + _zuul_routes(path, source, zuul)
    return facts


def _route_host(uri: str) -> str | None:
    m = re.match(r"^(?:lb|https?|ws|wss)://([\w.-]+)", uri.strip(), re.I)
    return m.group(1).lower() if m and m.group(1).lower() not in LOOPBACK else None


def _gateway_routes(path: str, source: str, routes: dict[str, dict[str, list[str]]]) -> list[Rewrite]:
    """Spring Cloud Gateway routes: a Path predicate, a uri (lb://service or a URL), and StripPrefix
    or RewritePath filters. Both the shortcut ("Path=/api/x/**") and expanded forms are read."""
    out = []
    for fields in routes.values():
        uri = (fields.get("uri") or [""])[0]
        preds = [v for k, vs in fields.items() if k.startswith("predicates") for v in vs]
        filters = [v for k, vs in fields.items() if k.startswith("filters") for v in vs]
        paths = []
        for p in preds:
            if p.lower().startswith("path="):
                paths += [x.strip() for x in p.split("=", 1)[1].split(",")]
            elif p.startswith("/"):
                paths.append(p.strip())  # expanded form: args.pattern / args._genkey_0
        strip, replacement = 0, None
        for f in filters:
            if m := re.match(r"(?i)stripprefix\s*=\s*(\d+)", f.strip()):
                strip = int(m.group(1))
            elif m := re.match(r"(?i)rewritepath\s*=\s*([^,]+),\s*(.+)", f.strip()):
                literal = re.split(r"[(\[.*+?$\\]", m.group(1).strip().lstrip("^"), maxsplit=1)[0]
                replacement = m.group(2).strip().split("$", 1)[0]
                paths = paths or [literal]
        for p in paths:
            out.append(
                Rewrite(
                    prefix=p, host=_route_host(uri), strip=strip, replacement=replacement, evidence=_ev(path, source, p)
                )
            )
    return out


def _zuul_routes(path: str, source: str, routes: dict[str, dict[str, str]]) -> list[Rewrite]:
    out = []
    for name, f in routes.items():
        if not f.get("path"):
            continue
        host = _route_host(f["url"]) if f.get("url") else (f.get("serviceid") or name).lower()
        keep = str(f.get("stripprefix", "true")).lower() == "false"
        literal = f["path"].rstrip("*").rstrip("/") or "/"
        out.append(
            Rewrite(
                prefix=f["path"],
                host=host,
                replacement=None if keep else "/" if literal != "/" else None,
                evidence=_ev(path, source, f["path"]),
            )
        )
    return out


def _yaml(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    for doc in yaml.safe_load_all(source):
        if not isinstance(doc, dict):
            continue
        kind = doc.get("kind")
        if isinstance(kind, str) and "apiVersion" in doc:
            _k8s(path, source, doc, facts)
            continue
        spring = doc.get("spring") if isinstance(doc.get("spring"), dict) else {}
        cfg = spring.get("config") if isinstance(spring.get("config"), dict) else {}
        activate = cfg.get("activate") if isinstance(cfg.get("activate"), dict) else {}
        doc_profile = activate.get("on-profile") or spring.get("profiles")
        doc_profile = doc_profile.lower() if isinstance(doc_profile, str) else None
        if doc_profile in SKIP_PROFILES:
            continue
        facts.extend(_flat(path, source, _flatten(doc), doc_profile))
        ingress = doc.get("ingress")
        if (
            posixpath.basename(path).lower().startswith("values")
            and isinstance(ingress, dict)
            and ingress.get("enabled")
        ):
            for h in ingress.get("hosts") or []:
                host = h.get("host") if isinstance(h, dict) else str(h)
                paths = (
                    [p.get("path") if isinstance(p, dict) else str(p) for p in (h.get("paths") or [])]
                    if isinstance(h, dict)
                    else []
                )
                facts.exposures.append(
                    Exposure(
                        via="ingress", host=host, paths=[p for p in paths if p], evidence=_ev(path, source, "ingress:")
                    )
                )
    return facts


def _k8s(path: str, source: str, doc: dict, facts: UnitFacts) -> None:
    kind, spec = doc.get("kind"), doc.get("spec") or {}
    name = (doc.get("metadata") or {}).get("name", "")
    if kind == "Ingress":
        for rule in spec.get("rules") or []:
            paths, service = [], None
            for p in ((rule.get("http") or {}).get("paths")) or []:
                paths.append(p.get("path") or "/")
                backend = p.get("backend") or {}
                service = service or (backend.get("service") or {}).get("name") or backend.get("serviceName")
            facts.exposures.append(
                Exposure(
                    via="ingress",
                    service=service,
                    host=rule.get("host"),
                    paths=paths,
                    evidence=_ev(path, source, f"name: {name}"),
                )
            )
    elif kind == "Route":  # OpenShift
        facts.exposures.append(
            Exposure(
                via="route",
                service=(spec.get("to") or {}).get("name"),
                host=spec.get("host"),
                paths=[spec.get("path") or "/"],
                evidence=_ev(path, source, f"name: {name}"),
            )
        )
    elif kind == "ConfigMap":
        facts.extend(_flat(path, source, {str(k): v for k, v in (doc.get("data") or {}).items()}))
    elif kind in ("Deployment", "StatefulSet", "DaemonSet", "DeploymentConfig", "Job", "CronJob"):
        if kind == "CronJob" and spec.get("schedule"):
            facts.schedules.append(
                Schedule(name=name, trigger=f"cron {spec['schedule']}", evidence=_ev(path, source, "schedule:"))
            )
        env = {}
        for c in _containers(spec):
            for e in c.get("env") or []:
                if isinstance(e, dict) and "name" in e and "value" in e:
                    env[str(e["name"])] = e["value"]
        facts.extend(_flat(path, source, env))


def _containers(spec: dict) -> list[dict]:
    template = spec.get("template") or (spec.get("jobTemplate") or {}).get("spec", {}).get("template") or {}
    return [c for c in ((template.get("spec") or {}).get("containers") or []) if isinstance(c, dict)]


# --- XML ------------------------------------------------------------------------------------------


_URLISH_ATTRS = {
    "url",
    "address",
    "host",
    "hostname",
    "serviceurl",
    "endpoint",
    "endpointaddress",
    "brokerurl",
    "provider-url",
    "providerurl",
    "connection-url",
    "wsdllocation",
    "wsdldocumenturl",
    "uri",
    "location",
}


def _text(el, child: str) -> str | None:
    for c in el:
        if _local(c.tag) == child and c.text:
            return c.text.strip()
    return None


def _all(el, child: str) -> list[str]:
    return [c.text.strip() for c in el.iter() if _local(c.tag) == child and c.text and c.text.strip()]


def _xml(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    root = SafeET.fromstring(source.encode("utf-8"), forbid_dtd=False, forbid_entities=True, forbid_external=True)
    tag = _local(root.tag)
    if tag == "definitions":
        return _wsdl(path, source, root)
    if tag == "ejb-jar":
        _ejb_jar(path, source, root, facts)
    elif tag in ("weblogic-ejb-jar", "jboss", "jboss-ejb3"):
        for bean in root.iter():
            if _local(bean.tag) in ("weblogic-enterprise-bean", "session", "entity", "message-driven"):
                name = _text(bean, "ejb-name")
                jndi = _all(bean, "jndi-name") + _all(bean, "local-jndi-name")
                if name and jndi:
                    facts.ejbs.append(EjbBean(name=name, kind="session", jndi=jndi, evidence=_ev(path, source, name)))
    elif tag == "application":
        for module in root.iter():
            if _local(module.tag) == "web":
                uri, ctx = _text(module, "web-uri"), _text(module, "context-root")
                if uri:
                    facts.exposures.append(
                        Exposure(
                            via="context-root",
                            service=re.sub(r"\.war$", "", posixpath.basename(uri)),
                            paths=["/" + (ctx or "").strip("/")],
                            evidence=_ev(path, source, uri),
                        )
                    )
    elif tag == "web-app":
        for m in root.iter():
            if _local(m.tag) == "servlet-mapping":
                for pattern in _all(m, "url-pattern"):
                    facts.routes.append(
                        Route(method="ANY", path=pattern, framework="servlet", evidence=_ev(path, source, pattern))
                    )
            elif _local(m.tag) == "env-entry":
                key, value = _text(m, "env-entry-name"), _text(m, "env-entry-value")
                if key and value:
                    ep = endpoint_from(key, value, _ev(path, source, key))
                    if ep:
                        facts.config_endpoints.append(ep)
    elif tag == "endpoints":  # sun-jaxws.xml
        for ep in root.iter():
            if _local(ep.tag) == "endpoint" and ep.get("name"):
                facts.soap_services.append(
                    SoapService(
                        name=ep.get("name"),
                        interface=_simple(ep.get("implementation")) or None,
                        address=ep.get("url-pattern"),
                        evidence=_ev(path, source, ep.get("name")),
                    )
                )
    elif tag in ("beans", "camelContext", "routes", "mule"):
        _spring_camel_mule(path, source, root, facts)
    _ejb_refs(path, source, root, facts)
    _generic(path, source, root, facts)
    return facts


def _ejb_jar(path: str, source: str, root, facts: UnitFacts) -> None:
    kinds = {"session": "session", "entity": "entity", "message-driven": "message-driven"}
    for bean in root.iter():
        t = _local(bean.tag)
        if t not in kinds:
            continue
        name = _text(bean, "ejb-name")
        if not name:
            continue
        kind = kinds[t]
        session_type = (_text(bean, "session-type") or "").lower()
        if session_type in ("stateless", "stateful", "singleton"):
            kind = session_type
        interfaces = [
            _simple(v)
            for c in ("home", "remote", "local-home", "local", "business-remote", "business-local", "service-endpoint")
            for v in _all(bean, c)
        ]
        impl = _simple(_text(bean, "ejb-class")) or None
        facts.ejbs.append(
            EjbBean(
                name=name,
                kind=kind,
                interfaces=sorted(set(interfaces)),
                implementation=impl,
                evidence=_ev(path, source, name),
            )
        )
        if t == "message-driven":
            dest = None
            for prop in bean.iter():
                name_el = _text(prop, "activation-config-property-name") or ""
                if _local(prop.tag) == "activation-config-property" and name_el in ("destination", "destinationLookup"):
                    dest = _text(prop, "activation-config-property-value")
            dest = dest or _text(bean, "message-destination-link") or _text(bean, "mapped-name")
            if dest:
                facts.topics.append(
                    Topic(
                        name=re.sub(r"^java:comp/env/", "", dest),
                        direction="consume",
                        system="jms",
                        evidence=_ev(path, source, dest),
                    )
                )


def _ejb_refs(path: str, source: str, root, facts: UnitFacts) -> None:
    for ref in root.iter():
        if _local(ref.tag) in ("ejb-ref", "ejb-local-ref"):
            target = _text(ref, "ejb-link") or _text(ref, "remote") or _text(ref, "local") or _text(ref, "ejb-ref-name")
            if target:
                target = (
                    target.split("#", 1)[-1]
                    if "#" in target
                    else _simple(target)
                    if "." in target and "/" not in target
                    else target
                )
                facts.clients.append(Client(kind="ejb", target=target, evidence=_ev(path, source, target)))


def _spring_camel_mule(path: str, source: str, root, facts: UnitFacts) -> None:
    for el in root.iter():
        t = _local(el.tag)
        ns = el.tag.split("}", 1)[0].lower() if "}" in el.tag else ""
        if t in ("from", "to", "toD", "wireTap", "enrich", "pollEnrich") and el.get("uri"):
            uri = el.get("uri")
            quote = uri.split("?", 1)[0]  # options can carry credentials
            facts.extend(camel(uri, "from" if t in ("from", "pollEnrich") else "to", _ev(path, source, uri, quote)))
        elif t == "client" and ("jaxws" in ns or "cxf" in ns) and el.get("address"):
            facts.clients.append(
                Client(kind="soap", target=el.get("address"), evidence=_ev(path, source, el.get("address")))
            )
        elif t in ("endpoint", "server") and ("jaxws" in ns or "cxf" in ns) and el.get("address"):
            name = (
                el.get("id") or _simple(el.get("implementor") or el.get("serviceClass")) or el.get("address").strip("/")
            )
            facts.soap_services.append(
                SoapService(name=name, address=el.get("address"), evidence=_ev(path, source, el.get("address")))
            )
        elif t == "bean":
            _bean(path, source, el, facts)
        elif "mule" in ns or "mulesoft" in ns:
            _mule(path, source, el, t, ns, facts)


def _bean(path: str, source: str, el, facts: UnitFacts) -> None:
    cls = el.get("class") or ""
    props = {p.get("name"): p.get("value") for p in el if _local(p.tag) == "property" and p.get("name")}
    ev = _ev(path, source, el.get("id") or cls)
    if cls.endswith("JaxWsPortProxyFactoryBean"):
        target = props.get("endpointAddress") or props.get("wsdlDocumentUrl") or props.get("serviceName")
        if target:
            facts.clients.append(Client(kind="soap", target=target.split("?", 1)[0], evidence=ev))
    elif cls.endswith(
        ("RmiProxyFactoryBean", "HttpInvokerProxyFactoryBean", "HessianProxyFactoryBean", "BurlapProxyFactoryBean")
    ):
        url = props.get("serviceUrl")
        if url:
            facts.clients.append(Client(kind="ejb" if url.startswith("rmi:") else "http", target=url, evidence=ev))
    elif cls.endswith("JmsTemplate") and props.get("defaultDestinationName"):
        facts.topics.append(Topic(name=props["defaultDestinationName"], direction="produce", system="jms", evidence=ev))
    elif cls.endswith(("MessageListenerContainer",)) and props.get("destinationName"):
        facts.topics.append(Topic(name=props["destinationName"], direction="consume", system="jms", evidence=ev))


def _mule(path: str, source: str, el, t: str, ns: str, facts: UnitFacts) -> None:
    ev = _ev(path, source, el.get("name") or el.get("path") or el.get("queue") or t)
    if t == "listener" and "http" in ns and el.get("path"):
        facts.routes.append(Route(method="ANY", path="/" + el.get("path").lstrip("/"), framework="mule", evidence=ev))
    elif t == "request-config" or (t == "request-connection" and el.get("host")):
        host = el.get("host")
        if host:
            ep = endpoint_from(f"mule {el.get('name') or t}.host", host, ev)
            if ep:
                facts.config_endpoints.append(ep)
    elif t in ("inbound-endpoint", "listener", "consume") and "jms" in ns:
        dest = el.get("queue") or el.get("topic") or el.get("destination")
        if dest:
            facts.topics.append(Topic(name=dest, direction="consume", system="jms", evidence=ev))
    elif t in ("outbound-endpoint", "publish") and "jms" in ns:
        dest = el.get("queue") or el.get("topic") or el.get("destination")
        if dest:
            facts.topics.append(Topic(name=dest, direction="produce", system="jms", evidence=ev))
    elif t == "consumer-config" and "ws" in ns and el.get("serviceAddress"):
        facts.clients.append(Client(kind="soap", target=el.get("serviceAddress"), evidence=ev))


def _generic(path: str, source: str, root, facts: UnitFacts) -> None:
    """Any element or attribute that names a connection: datasource URLs, broker URLs, hosts,
    provider URLs, bean properties, Tomcat Resources, JBoss and WebLogic datasources."""
    seen = {(e.kind, e.host) for e in facts.config_endpoints}
    for el in root.iter():
        t = _local(el.tag)
        owner = el.get("name") or el.get("id") or el.get("jndi-name") or t
        candidates: list[tuple[str, str]] = []
        for prop in el:  # Spring bean properties, keyed by the bean's class so its kind is clear
            if _local(prop.tag) == "property" and prop.get("name") and prop.get("value"):
                candidates.append((f"{el.get('class') or owner}.{prop.get('name')}", prop.get("value")))
        if t in ("from", "to", "toD", "wireTap", "enrich", "pollEnrich"):
            continue  # handled as routes
        for attr, value in el.attrib.items():
            if _local(attr).lower() in _URLISH_ATTRS:
                candidates.append((f"{owner}.{_local(attr)}", value))
        if t.lower() in _URLISH_ATTRS and el.text and el.text.strip():
            candidates.append((f"{owner}.{t}", el.text.strip()))
        for key, value in candidates:
            ep = endpoint_from(key, value, _ev(path, source, value, key))
            if ep is not None and (ep.kind, ep.host) not in seen:
                seen.add((ep.kind, ep.host))
                facts.config_endpoints.append(ep)


def _wsdl(path: str, source: str, root) -> UnitFacts:
    facts = UnitFacts()
    for svc in root.iter():
        if _local(svc.tag) != "service" or not svc.get("name"):
            continue
        for port in svc:
            for addr in port:
                if _local(addr.tag) == "address" and addr.get("location"):
                    ep = endpoint_from(
                        f"wsdl {svc.get('name')}", addr.get("location"), _ev(path, source, svc.get("name"))
                    )
                    if ep is not None:
                        ep.kind = "soap"
                        facts.config_endpoints.append(ep)
    return facts


def wsdl_services(path: str, raw: bytes) -> list[str]:
    """Service names a WSDL in the repo declares: the SOAP contracts the repo carries."""
    if not path.lower().endswith(".wsdl") or len(raw) > MAX_BYTES:
        return []
    try:
        root = SafeET.fromstring(raw, forbid_dtd=False, forbid_entities=True, forbid_external=True)
    except Exception:
        return []
    return sorted({s.get("name") for s in root.iter() if _local(s.tag) == "service" and s.get("name")})
