"""Where a frontend's calls actually go: its base URLs and the proxies in front of the backends.

- Public env files (`.env`, `.env.production`, ...): only keys a bundler ships to the browser
  (`VITE_`, `REACT_APP_`, `NEXT_PUBLIC_`, `NG_APP_`, `VUE_APP_`, ...). Any other key is skipped
  without being read, since these files also hold server secrets.
- Angular environment files (`environments/environment.prod.ts`): the object's string values.
- Dev-server proxies: Angular `proxy.conf.json`/`.js`, Vite, Vue CLI, webpack `devServer`, and
  `setupProxy.js` (http-proxy-middleware), with their path rewrites.
- nginx: `location` blocks with `proxy_pass` and `rewrite`, and `upstream` names.

A base URL becomes a config endpoint (with a host) or a config value (a path such as "/api"); a
proxy becomes a Rewrite, so the join can follow "/api/orders" to the service that serves "/orders"."""

from __future__ import annotations

import json
import posixpath
import re

from ..models import ConfigValue, Evidence, Rewrite, UnitFacts
from .endpoints import LOOPBACK, endpoint_from

PUBLIC_PREFIXES = (
    "VITE_",
    "REACT_APP_",
    "NEXT_PUBLIC_",
    "NG_APP_",
    "VUE_APP_",
    "PUBLIC_",
    "EXPO_PUBLIC_",
    "GATSBY_",
    "NUXT_PUBLIC_",
    "STORYBOOK_",
)
PUBLIC_ENV = re.compile(r"^\.env(\.(production|prod|staging|stage|uat|preprod))?$", re.I)
ENVIRONMENT_TS = re.compile(r"(^|/)environments?/environment(\.(prod|production|staging|stage|uat))?\.ts$", re.I)
PROXY_FILES = re.compile(
    r"(^|/)(proxy\.conf(ig)?\.(json|js|mjs|cjs)|vite\.config\.(ts|js|mjs|mts|cjs)|vue\.config\.(js|ts)|"
    r"setupProxy\.(js|ts)|webpack(\.\w+)?\.config\.(js|ts)|craco\.config\.(js|ts))$",
    re.I,
)
NGINX_DIRS = {"nginx", "conf.d", "sites-available", "sites-enabled", "nginx-conf", "proxy"}
URLISH_KEY = re.compile(r"(url|uri|base|endpoint|api|host|server|backend|gateway)", re.I)


def _line(source: str, needle: str) -> int:
    i = source.find(needle) if needle else -1
    return 1 if i < 0 else source.count("\n", 0, i) + 1


def _ev(path: str, source: str, needle: str, quote: str | None = None) -> Evidence:
    return Evidence(path=path, line=_line(source, needle), quote=(quote or needle)[:120] or None)


def is_frontend_config(path: str) -> bool:
    name = posixpath.basename(path)
    parts = path.lower().split("/")[:-1]
    if PUBLIC_ENV.match(name) or ENVIRONMENT_TS.search(path) or PROXY_FILES.search(path):
        return True
    if name.lower().endswith((".conf", ".conf.template")):
        return name.lower().startswith(("nginx", "default")) or any(p in NGINX_DIRS for p in parts)
    return False


def frontend_facts(path: str, source: str) -> UnitFacts:
    name = posixpath.basename(path)
    if PUBLIC_ENV.match(name):
        return _public_env(path, source)
    if ENVIRONMENT_TS.search(path):
        return _environment_ts(path, source)
    if PROXY_FILES.search(path):
        return _proxies(path, source)
    return _nginx(path, source)


def base_value(key: str, value: object, evidence: Evidence, facts: UnitFacts, profile: str | None = None) -> None:
    """A URL becomes an endpoint; a path ("/api") under a URL-ish key becomes a config value."""
    if not isinstance(value, str):
        return
    ep = endpoint_from(key, value, evidence, profile)
    if ep is not None:
        facts.config_endpoints.append(ep)
    elif value.startswith("/") and " " not in value and len(value) < 200 and URLISH_KEY.search(key):
        facts.config_values.append(ConfigValue(key=key, value=value.split("?", 1)[0], evidence=evidence))


def _public_env(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    for line in source.splitlines():
        m = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=\s*(.*)$", line)
        if not m or not m.group(1).startswith(PUBLIC_PREFIXES):
            continue  # not shipped to the browser: possibly a secret, never read
        key, value = m.group(1), m.group(2).strip().strip("\"'")
        base_value(key, value, _ev(path, source, key), facts)
    return facts


def _environment_ts(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    body = source.split("environment", 1)[-1]
    for key, value in re.findall(r"""(\w+)\s*:\s*['"`]([^'"`\n]+)['"`]""", body):
        base_value(f"environment.{key}", value, _ev(path, source, key), facts)
    return facts


def _block(text: str, start: int) -> str:
    """The balanced {...} starting at text[start] == "{"."""
    depth = 0
    for i in range(start, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start : i + 1]
    return text[start:]


def _host(target: str | None) -> str | None:
    if not target or "://" not in target:
        return None
    host = target.split("://", 1)[1].split("/", 1)[0].split(":", 1)[0].split("@")[-1].lower()
    return None if host in LOOPBACK or "{" in host or "$" in host else host


def _rewrite_from(block: str, prefix: str) -> tuple[str | None, int]:
    """(replacement, strip) for a proxy block's pathRewrite or rewrite function."""
    m = re.search(r"""pathRewrite\s*:\s*\{\s*['"]\^?([^'"]*)['"]\s*:\s*['"]([^'"]*)['"]""", block)
    if m and prefix.startswith(m.group(1).replace("\\/", "/").rstrip("/") or "/"):
        return m.group(2), 0
    m = re.search(r"""\.replace\(\s*/\^?((?:\\/|[^/])*)/\w*\s*,\s*['"]([^'"]*)['"]""", block)
    if m:
        return m.group(2), 0
    return None, 0


def _proxies(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    if path.lower().endswith(".json"):
        try:
            doc = json.loads(source)
        except ValueError:
            return facts
        if isinstance(doc, dict):
            for prefix, spec in doc.items():
                if not isinstance(spec, dict) or not str(prefix).startswith("/"):
                    continue
                rewrite = spec.get("pathRewrite") if isinstance(spec.get("pathRewrite"), dict) else {}
                repl = next(iter(rewrite.values()), None) if rewrite else None
                facts.rewrites.append(
                    Rewrite(
                        prefix=str(prefix),
                        host=_host(spec.get("target")),
                        replacement=repl,
                        evidence=_ev(path, source, f'"{prefix}"'),
                    )
                )
        return facts
    # JS/TS configs: '/api': { target: '...', ... } and '/api': 'http://...'
    for m in re.finditer(r"""['"](/[\w\-/.*]*)['"]\s*:\s*(\{|['"]([^'"]+)['"])""", source):
        prefix = m.group(1)
        if m.group(2) == "{":
            block = _block(source, m.start(2))
            target = re.search(r"""target\s*:\s*['"`]([^'"`]+)['"`]""", block)
            if not target and "pathRewrite" not in block and "rewrite" not in block:
                continue
            repl, strip = _rewrite_from(block, prefix)
            facts.rewrites.append(
                Rewrite(
                    prefix=prefix,
                    host=_host(target.group(1) if target else None),
                    replacement=repl,
                    strip=strip,
                    evidence=_ev(path, source, m.group(0)),
                )
            )
        elif m.group(3) and "://" in m.group(3):
            facts.rewrites.append(
                Rewrite(prefix=prefix, host=_host(m.group(3)), evidence=_ev(path, source, m.group(0)))
            )
    # http-proxy-middleware: createProxyMiddleware('/api', {...}) or createProxyMiddleware({ pathFilter: '/api', ... })
    for m in re.finditer(r"""createProxyMiddleware\(\s*(?:['"](/[^'"]*)['"]\s*,\s*)?(\{)""", source):
        block = _block(source, m.start(2))
        prefix = (
            m.group(1) or (re.search(r"""(?:pathFilter|context)\s*:\s*['"](/[^'"]*)['"]""", block) or [None, None])[1]
        )
        if not prefix:
            continue
        target = re.search(r"""target\s*:\s*['"`]([^'"`]+)['"`]""", block)
        repl, strip = _rewrite_from(block, prefix)
        facts.rewrites.append(
            Rewrite(
                prefix=prefix,
                host=_host(target.group(1) if target else None),
                replacement=repl,
                strip=strip,
                evidence=_ev(path, source, m.group(0)),
            )
        )
    return facts


def _nginx(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    text = re.sub(r"#[^\n]*", "", source)
    upstreams = {}
    for m in re.finditer(r"\bupstream\s+([\w.-]+)\s*\{", text):
        server = re.search(r"\bserver\s+([\w.-]+)", _block(text, m.end() - 1))
        if server:
            upstreams[m.group(1)] = server.group(1)
    for m in re.finditer(r"\blocation\s+(?:(=|\^~|~\*?)\s*)?(\S+)\s*\{", text):
        modifier, loc = m.group(1), m.group(2)
        block = _block(text, m.end() - 1)
        prefix = (
            loc
            if not modifier or not modifier.startswith("~")
            else re.split(r"[(\[.*+?$\\]", loc.lstrip("^"), maxsplit=1)[0]
        )
        if not prefix.startswith("/"):
            continue
        proxy = re.search(r"\bproxy_pass\s+([^;\s]+)\s*;", block)
        rewrite = re.search(r"\brewrite\s+\^?(/[^\s(]*)\(?[^\s]*\s+(/[^\s$]*)\$\d", block)
        if not proxy and not rewrite:
            continue
        host, replacement = None, None
        if proxy:
            target = proxy.group(1)
            rest = target.split("://", 1)[-1]
            name, _, uri = rest.partition("/")
            name = name.split(":", 1)[0]
            host = _host(f"http://{upstreams.get(name, name)}")
            if "/" in rest:
                replacement = "/" + uri  # proxy_pass with a URI replaces the location's prefix
        if rewrite:
            replacement = rewrite.group(2)
        facts.rewrites.append(
            Rewrite(prefix=prefix, host=host, replacement=replacement, evidence=_ev(path, source, m.group(0)))
        )
    return facts
