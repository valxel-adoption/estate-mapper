"""TypeScript and JavaScript: Express, Fastify and Koa routers, NestJS controllers, axios, fetch and
Angular HttpClient, gRPC services and clients from @grpc/grpc-js, kafkajs, and process.env keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, GrpcService, Route, Topic, UnitFacts
from .base import HTTP_METHODS, evidence, looks_like_route, looks_like_url, parse, text, unquote, walk

STRING_TYPES = ("string", "template_string")
ROUTER_OBJECTS = re.compile(r"^(app|router|api|server|fastify|routes?|r|v\d+|\w*[Rr]outer|\w*[Aa]pp)$")
NEST_VERBS = {"Get": "GET", "Post": "POST", "Put": "PUT", "Delete": "DELETE", "Patch": "PATCH", "All": "ANY"}
HTTP_CLIENT_OBJECTS = re.compile(r"(axios|http|client|api|got|superagent|request|ky)", re.I)


def _string(node: ts.Node | None) -> str | None:
    if node is None or node.type not in STRING_TYPES:
        return None
    return unquote(text(node))


_ENV_EXPR = re.compile(r"^(?:import\.meta\.env|process\.env)\.([A-Za-z_]\w*)$")


def _env_key(expr: str, bindings: dict[str, str]) -> str | None:
    """`${KEY}` for an expression that reads a base URL from config: environment.apiUrl (Angular),
    import.meta.env.VITE_API_URL (Vite), process.env.REACT_APP_API (CRA, Node), or a field or
    constant bound to one of those."""
    expr = expr.strip()
    if m := _ENV_EXPR.match(expr):
        return f"${{{m.group(1)}}}"
    if re.match(r"^environment\.\w+$", expr):
        return f"${{{expr}}}"
    name = expr.removeprefix("this.")
    return bindings.get(name)


def _url(node: ts.Node | None, bindings: dict[str, str]) -> str | None:
    """A URL argument: a literal; a template or concatenation that starts from a configured base
    (`${environment.apiUrl}/orders`, apiBase + "/orders"); or a name bound to one."""
    if node is None:
        return None
    if node.type in ("identifier", "member_expression"):
        return _env_key(text(node), bindings)
    if node.type == "template_string":
        raw = text(node)
        m = re.match(r"^`\$\{\s*([\w.$]+)\s*\}(.*)`$", raw, re.S)
        if m and (base := _env_key(m.group(1), bindings)):
            return base + (unquote("`" + m.group(2) + "`") or "")
        return _string(node)
    if node.type == "binary_expression":
        op = node.child_by_field_name("operator")
        left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
        if op is not None and text(op) in ("??", "||"):
            return _url(left, bindings) or _url(right, bindings)
        if op is not None and text(op) == "+":
            head = _url(left, bindings)
            if head is None:
                return None
            tail = _string(right) if right is not None and right.type in STRING_TYPES else "{param}"
            return head + (tail or "")
        return None
    if node.type == "parenthesized_expression" and node.named_children:
        return _url(node.named_children[0], bindings)
    return _string(node)


def url_bindings(root: ts.Node) -> dict[str, str]:
    """Constants and class fields that hold a configured base URL, in source order:
    `const API = import.meta.env.VITE_API_URL`, `private base = `${environment.apiUrl}/owners``."""
    out: dict[str, str] = {}
    for node in walk(root):
        if node.type == "variable_declarator":
            name, value = node.child_by_field_name("name"), node.child_by_field_name("value")
        elif node.type in ("public_field_definition", "field_definition"):
            name, value = (
                node.child_by_field_name("name") or node.child_by_field_name("property"),
                node.child_by_field_name("value"),
            )
        else:
            continue
        if name is None or value is None or name.type not in ("identifier", "property_identifier"):
            continue
        url = _url(value, out)
        if url and (url.startswith(("${", "/", "http")) and "${" in url or url.startswith("http")):
            out[text(name)] = url
    return out


def _args(call: ts.Node) -> list[ts.Node]:
    args = call.child_by_field_name("arguments")
    return [] if args is None else [c for c in args.named_children if c.type != "comment"]


def _decorator_call(dec: ts.Node) -> tuple[str, list[ts.Node]]:
    expr = dec.named_children[0] if dec.named_children else None
    if expr is None:
        return "", []
    if expr.type == "call_expression":
        return text(expr.child_by_field_name("function")).rsplit(".", 1)[-1], _args(expr)
    return text(expr).rsplit(".", 1)[-1], []


def _class_decorators(cls: ts.Node) -> list[ts.Node]:
    decs = [c for c in cls.children if c.type == "decorator"]
    parent = cls.parent
    if parent is not None and parent.type == "export_statement":
        decs += [c for c in parent.children if c.type == "decorator"]
    return decs


def _join(base: str, sub: str) -> str:
    parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _nest(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    base = None
    for dec in _class_decorators(cls):
        name, args = _decorator_call(dec)
        if name == "Controller":
            base = (_string(args[0]) if args else "") or ""
    if base is None:
        return
    body = cls.child_by_field_name("body")
    if body is None:
        return
    pending: list[ts.Node] = []
    for member in body.children:
        if member.type == "decorator":
            pending.append(member)
            continue
        if member.type == "method_definition":
            for dec in pending:
                name, args = _decorator_call(dec)
                if name in NEST_VERBS:
                    sub = (_string(args[0]) if args else "") or ""
                    facts.routes.append(
                        Route(
                            method=NEST_VERBS[name],
                            path=_join(base, sub),
                            framework="nestjs",
                            handler=f"{text(cls.child_by_field_name('name'))}.{text(member.child_by_field_name('name'))}",
                            evidence=evidence(path, dec),
                        )
                    )
        pending = []


def _call(path: str, call: ts.Node, facts: UnitFacts, bindings: dict[str, str] | None = None) -> None:
    fn = call.child_by_field_name("function")
    args = _args(call)
    first = _string(args[0]) if args else None
    target = _url(args[0], bindings or {}) if args else None

    if fn is not None and fn.type == "identifier":
        if text(fn) == "fetch" and target and looks_like_url(target):
            facts.clients.append(Client(kind="http", target=target, evidence=evidence(path, call)))
        return
    if fn is None or fn.type != "member_expression":
        return
    obj = text(fn.child_by_field_name("object"))
    prop = text(fn.child_by_field_name("property"))
    obj_tail = obj.rsplit(".", 1)[-1]

    if prop in HTTP_METHODS | {"all", "route"} and first and looks_like_route(first) and ROUTER_OBJECTS.match(obj_tail):
        facts.routes.append(
            Route(
                method="ANY" if prop in ("all", "route") else prop.upper(),
                path=first,
                framework="express",
                evidence=evidence(path, call),
            )
        )
    elif prop in HTTP_METHODS and target and looks_like_url(target) and HTTP_CLIENT_OBJECTS.search(obj_tail):
        facts.clients.append(Client(kind="http", target=target, method=prop.upper(), evidence=evidence(path, call)))
    elif prop == "addService" and args:
        m = re.search(r"(\w+)\.service$", text(args[0]))
        if m:
            facts.grpc_services.append(GrpcService(service=m.group(1), evidence=evidence(path, call)))
    elif prop in ("send", "subscribe") and args and args[0].type == "object":
        for pair in args[0].named_children:
            if pair.type != "pair":
                continue
            key = text(pair.child_by_field_name("key"))
            value = pair.child_by_field_name("value")
            names: list[str] = []
            if key == "topic":
                names = [n for n in [_string(value)] if n]
            elif key == "topics" and value is not None and value.type == "array":
                names = [n for c in value.named_children if (n := _string(c))]
            for name in names:
                facts.topics.append(
                    Topic(
                        name=name,
                        direction="produce" if prop == "send" else "consume",
                        evidence=evidence(path, call),
                    )
                )


def _new(path: str, node: ts.Node, facts: UnitFacts) -> None:
    ctor = node.child_by_field_name("constructor")
    name = text(ctor).rsplit(".", 1)[-1]
    if ctor is not None and ctor.type == "member_expression" and name.endswith(("Service", "Client")):
        facts.clients.append(Client(kind="grpc", target=name, evidence=evidence(path, node)))


def _env(path: str, node: ts.Node, facts: UnitFacts) -> None:
    obj = node.child_by_field_name("object")
    if text(obj) == "process.env":
        facts.config_keys.append(
            ConfigKey(key=text(node.child_by_field_name("property")), evidence=evidence(path, node))
        )


class TypeScriptPack:
    languages = ("typescript", "javascript")

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        grammar = "typescript" if path.endswith(".ts") else "tsx"
        root = parse(grammar, source)
        bindings = url_bindings(root)
        for node in walk(root):
            if node.type == "class_declaration":
                _nest(path, node, facts)
            elif node.type == "call_expression":
                _call(path, node, facts, bindings)
            elif node.type == "new_expression":
                _new(path, node, facts)
            elif node.type == "member_expression":
                _env(path, node, facts)
        return facts
