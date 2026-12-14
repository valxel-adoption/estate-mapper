"""Go: net/http, gorilla/mux, gin, echo and chi routes, gRPC servers and clients, net/http clients,
database/sql queries and GORM table names, Kafka writers and readers, and os.Getenv keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, Entity, GrpcService, Route, Topic, UnitFacts
from .base import evidence, looks_like_route, looks_like_url, parse, text, unquote, walk
from .sql import table_access

STRING_TYPES = ("interpreted_string_literal", "raw_string_literal")
ROUTE_FUNCS = {
    "HandleFunc": "ANY",
    "Handle": "ANY",
    "GET": "GET",
    "POST": "POST",
    "PUT": "PUT",
    "DELETE": "DELETE",
    "PATCH": "PATCH",
    "Any": "ANY",
    "Get": "GET",
    "Post": "POST",
    "Put": "PUT",
    "Delete": "DELETE",
    "Patch": "PATCH",
}
HTTP_CLIENT_FUNCS = {"Get": "GET", "Post": "POST", "Head": "HEAD", "PostForm": "POST"}
SQL_FUNCS = {"Query", "QueryRow", "QueryContext", "QueryRowContext", "Exec", "ExecContext", "Prepare", "Raw"}
WRITER_TYPES = {"Writer", "ProducerMessage", "Message"}
READER_TYPES = {"ReaderConfig", "Reader"}


def _string(node: ts.Node | None) -> str | None:
    if node is None or node.type not in STRING_TYPES:
        return None
    raw = text(node)
    return raw[1:-1] if node.type == "raw_string_literal" else unquote(raw)


def _path_string(node: ts.Node | None) -> str | None:
    """A route path: a literal, or a prefix variable joined to a literal (`baseUrl + "/cart"`).
    The variable part is dropped, since it's a deploy-time prefix, not part of the route."""
    if node is None:
        return None
    if node.type in STRING_TYPES:
        return _string(node)
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
        right = _path_string(node.child_by_field_name("right"))
        left = node.child_by_field_name("left")
        left_str = _path_string(left) if left is not None and left.type != "identifier" else ""
        if right is not None and left_str is not None:
            return (left_str or "") + right
    return None


def _method_name(node: ts.Node) -> str | None:
    """A method from a string ("GET") or a net/http constant (http.MethodGet)."""
    value = _string(node)
    if value:
        return value.upper()
    m = re.fullmatch(r"(?:http\.)?Method(\w+)", text(node))
    return m.group(1).upper() if m else None


def _args(call: ts.Node) -> list[ts.Node]:
    args = call.child_by_field_name("arguments")
    return [] if args is None else [c for c in args.named_children if c.type != "comment"]


def _call(path: str, call: ts.Node, facts: UnitFacts) -> None:
    fn = call.child_by_field_name("function")
    if fn is None or fn.type != "selector_expression":
        return
    pkg = text(fn.child_by_field_name("operand"))
    name = text(fn.child_by_field_name("field"))
    args = _args(call)
    first = _string(args[0]) if args else None
    route = _path_string(args[0]) if args else None

    if name in ROUTE_FUNCS and route and looks_like_route(route):
        first = route
        method = ROUTE_FUNCS[name]
        parent = call.parent
        if (
            parent is not None
            and parent.type == "selector_expression"
            and text(parent.child_by_field_name("field")) == "Methods"
        ):
            outer = parent.parent
            if outer is not None and outer.type == "call_expression":
                methods = [m for a in _args(outer) if (m := _method_name(a))]
                if methods:
                    for m in methods:
                        facts.routes.append(
                            Route(method=m.upper(), path=first, framework="go-http", evidence=evidence(path, call))
                        )
                    return
        facts.routes.append(Route(method=method, path=first, framework="go-http", evidence=evidence(path, call)))
        return
    m = re.match(r"Register(\w+)Server$", name)
    if m:
        facts.grpc_services.append(GrpcService(service=m.group(1), evidence=evidence(path, call)))
        return
    m = re.match(r"New(\w+)Client$", name)
    if m and m.group(1).endswith("Service"):
        facts.clients.append(Client(kind="grpc", target=m.group(1), evidence=evidence(path, call)))
        return
    if pkg == "http" and name in HTTP_CLIENT_FUNCS and first and looks_like_url(first):
        facts.clients.append(
            Client(kind="http", target=first, method=HTTP_CLIENT_FUNCS[name], evidence=evidence(path, call))
        )
        return
    if pkg == "http" and name in ("NewRequest", "NewRequestWithContext"):
        rest = args[1:] if name == "NewRequestWithContext" else args
        method = _string(rest[0]) if rest else None
        target = _string(rest[1]) if len(rest) > 1 else None
        if target and looks_like_url(target):
            facts.clients.append(Client(kind="http", target=target, method=method, evidence=evidence(path, call)))
        return
    if name in SQL_FUNCS:
        query = next((s for a in args if (s := _string(a))), None)
        if query:
            for table, access in table_access(query):
                facts.entities.append(Entity(name=table, table=table, access=access, evidence=evidence(path, call)))
        return
    if pkg == "os" and name in ("Getenv", "LookupEnv") and first:
        facts.config_keys.append(ConfigKey(key=first, evidence=evidence(path, call)))


def _composite(path: str, node: ts.Node, facts: UnitFacts) -> None:
    type_name = text(node.child_by_field_name("type")).rsplit(".", 1)[-1]
    if type_name not in WRITER_TYPES | READER_TYPES:
        return
    body = node.child_by_field_name("body")
    if body is None:
        return
    for el in body.named_children:
        if el.type != "keyed_element" or len(el.named_children) < 2:
            continue
        key, value = el.named_children[0], el.named_children[-1]
        if text(key) not in ("Topic", "GroupTopics"):
            continue
        inner = value.named_children[0] if value.type == "literal_element" and value.named_children else value
        topic = _string(inner)
        if topic:
            facts.topics.append(
                Topic(
                    name=topic,
                    direction="produce" if type_name in WRITER_TYPES else "consume",
                    evidence=evidence(path, el),
                )
            )


def _table_name(path: str, node: ts.Node, facts: UnitFacts) -> None:
    if text(node.child_by_field_name("name")) != "TableName":
        return
    receiver = text(node.child_by_field_name("receiver")).strip("()* ").split()[-1:]
    for n in walk(node):
        if n.type == "return_statement":
            value = next((s for c in walk(n) if (s := _string(c))), None)
            if value:
                facts.entities.append(
                    Entity(name=receiver[0] if receiver else value, table=value, evidence=evidence(path, node))
                )
            return


class GoPack:
    languages = ("go",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        for node in walk(parse("go", source)):
            if node.type == "call_expression":
                _call(path, node, facts)
            elif node.type == "composite_literal":
                _composite(path, node, facts)
            elif node.type == "method_declaration":
                _table_name(path, node, facts)
        return facts
