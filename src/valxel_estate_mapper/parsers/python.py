"""Python: FastAPI, Flask and Django routes, SQLAlchemy and Django models, requests, httpx and
aiohttp, gRPC servicers and stubs, Kafka producers and consumers, Celery tasks, and environment keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, Entity, GrpcService, Route, Topic, UnitFacts
from .base import HTTP_METHODS, evidence, looks_like_url, parse, text, unquote, walk

ROUTE_OBJECTS = re.compile(r"^(app|api|router|bp|blueprint|\w*_router|\w*_bp|\w*[Rr]outer)$")
HTTP_CLIENTS = re.compile(r"^(requests|httpx|session|client|aiohttp|\w*_client|\w*session)$")
_DJANGO_PARAM = re.compile(r"<(?:\w+:)?\w+>")


def _string(node: ts.Node | None) -> str | None:
    if node is None or node.type != "string":
        return None
    return unquote(text(node))


def _args(call: ts.Node) -> tuple[list[ts.Node], dict[str, ts.Node]]:
    args = call.child_by_field_name("arguments")
    positional: list[ts.Node] = []
    keywords: dict[str, ts.Node] = {}
    if args is None:
        return positional, keywords
    for child in args.named_children:
        if child.type == "keyword_argument":
            keywords[text(child.child_by_field_name("name"))] = child.child_by_field_name("value")
        elif child.type != "comment":
            positional.append(child)
    return positional, keywords


def _strings(node: ts.Node | None) -> list[str]:
    if node is None:
        return []
    if node.type == "string":
        v = _string(node)
        return [v] if v is not None else []
    if node.type in ("list", "tuple", "set"):
        return [v for c in node.named_children if (v := _string(c)) is not None]
    return []


def _decorated(path: str, node: ts.Node, facts: UnitFacts) -> None:
    fn = node.child_by_field_name("definition")
    handler = text(fn.child_by_field_name("name")) if fn is not None else None
    for dec in (c for c in node.children if c.type == "decorator"):
        expr = dec.named_children[0] if dec.named_children else None
        if expr is None:
            continue
        if expr.type != "call":
            if text(expr).rsplit(".", 1)[-1] in ("task", "shared_task") and handler:
                facts.topics.append(
                    Topic(name=handler, direction="consume", system="celery", evidence=evidence(path, dec))
                )
            continue
        func = expr.child_by_field_name("function")
        if func is None or func.type != "attribute":
            continue
        obj = text(func.child_by_field_name("object")).rsplit(".", 1)[-1]
        attr = text(func.child_by_field_name("attribute"))
        positional, keywords = _args(expr)
        if attr in ("task", "shared_task") and handler:
            name = (_strings(keywords.get("name")) or [handler])[0]
            facts.topics.append(Topic(name=name, direction="consume", system="celery", evidence=evidence(path, dec)))
            continue
        if not ROUTE_OBJECTS.match(obj):
            continue
        route = _string(positional[0]) if positional else None
        if route is None or not route.startswith("/"):
            continue
        if attr in HTTP_METHODS or attr in ("api_route", "websocket"):
            methods = [attr.upper()] if attr in HTTP_METHODS else _strings(keywords.get("methods")) or ["ANY"]
            framework = "fastapi"
        elif attr == "route":
            methods = [m.upper() for m in _strings(keywords.get("methods"))] or ["GET"]
            framework = "flask"
        else:
            continue
        for m in methods:
            facts.routes.append(
                Route(
                    method=m.upper(),
                    path=_DJANGO_PARAM.sub("{param}", route),
                    framework=framework,
                    handler=handler,
                    evidence=evidence(path, dec),
                )
            )


def _class(path: str, node: ts.Node, facts: UnitFacts) -> None:
    name = text(node.child_by_field_name("name"))
    supers = text(node.child_by_field_name("superclasses"))
    body = node.child_by_field_name("body")
    if body is None:
        return
    for stmt in body.named_children:
        expr = stmt.named_children[0] if stmt.type == "expression_statement" and stmt.named_children else None
        if expr is not None and expr.type == "assignment" and text(expr.child_by_field_name("left")) == "__tablename__":
            table = _string(expr.child_by_field_name("right"))
            if table:
                facts.entities.append(Entity(name=name, table=table, evidence=evidence(path, expr)))
                return
    if re.search(r"\bmodels\.Model\b", supers):
        facts.entities.append(Entity(name=name, table=name.lower(), evidence=evidence(path, node)))
    m = re.search(r"(\w+)Servicer\b", supers)
    if m:
        methods = [
            text(c.child_by_field_name("name"))
            for c in body.named_children
            if c.type == "function_definition" and not text(c.child_by_field_name("name")).startswith("_")
        ]
        facts.grpc_services.append(GrpcService(service=m.group(1), methods=methods, evidence=evidence(path, node)))


def _call(path: str, call: ts.Node, facts: UnitFacts) -> None:
    func = call.child_by_field_name("function")
    if func is None:
        return
    positional, keywords = _args(call)
    first = _string(positional[0]) if positional else None
    fname = text(func)
    tail = fname.rsplit(".", 1)[-1]

    if func.type == "identifier" and tail in ("path", "re_path") and first is not None:
        route = "/" + _DJANGO_PARAM.sub("{param}", first.lstrip("^").rstrip("$"))
        facts.routes.append(Route(method="ANY", path=route, framework="django", evidence=evidence(path, call)))
        return
    if func.type == "attribute":
        obj = text(func.child_by_field_name("object")).rsplit(".", 1)[-1]
        if tail in HTTP_METHODS | {"request"} and HTTP_CLIENTS.match(obj):
            target, method = first, tail.upper()
            if tail == "request" and len(positional) > 1:
                method, target = (first or "").upper(), _string(positional[1])
            if target and looks_like_url(target):
                facts.clients.append(Client(kind="http", target=target, method=method, evidence=evidence(path, call)))
            return
        if tail in ("send", "produce") and first and re.search(r"producer|kafka", obj, re.I):
            facts.topics.append(Topic(name=first, direction="produce", evidence=evidence(path, call)))
            return
        if tail == "subscribe" and positional:
            for name in _strings(positional[0]):
                facts.topics.append(Topic(name=name, direction="consume", evidence=evidence(path, call)))
            return
        if tail in ("get", "getenv") and fname in ("os.environ.get", "os.getenv") and first:
            facts.config_keys.append(ConfigKey(key=first, evidence=evidence(path, call)))
            return
    m = re.match(r"add_(\w+)Servicer_to_server$", tail)
    if m:
        facts.grpc_services.append(GrpcService(service=m.group(1), evidence=evidence(path, call)))
        return
    m = re.match(r"(\w+)Stub$", tail)
    if m:
        facts.clients.append(Client(kind="grpc", target=m.group(1), evidence=evidence(path, call)))
        return
    if tail == "KafkaConsumer":
        for node in positional:
            for name in _strings(node):
                facts.topics.append(Topic(name=name, direction="consume", evidence=evidence(path, call)))


def _subscript(path: str, node: ts.Node, facts: UnitFacts) -> None:
    if text(node.child_by_field_name("value")) == "os.environ":
        key = _string(node.child_by_field_name("subscript"))
        if key:
            facts.config_keys.append(ConfigKey(key=key, evidence=evidence(path, node)))


class PythonPack:
    languages = ("python",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        for node in walk(parse("python", source)):
            if node.type == "decorated_definition":
                _decorated(path, node, facts)
            elif node.type == "class_definition":
                _class(path, node, facts)
            elif node.type == "call":
                _call(path, node, facts)
            elif node.type == "subscript":
                _subscript(path, node, facts)
        return facts
