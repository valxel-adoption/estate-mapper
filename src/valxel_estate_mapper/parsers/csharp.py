"""C# and .NET: ASP.NET Core and Web API controller routes and minimal APIs, HttpClient calls, gRPC
services and clients, WCF service contracts and clients, Entity Framework tables and raw SQL,
ADO.NET and Dapper commands (stored procedures included), Kafka, RabbitMQ and Azure Service Bus,
and IConfiguration keys."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, Entity, GrpcService, Route, Schedule, SoapService, Topic, UnitFacts
from .base import HTTP_METHODS, evidence, looks_like_url, parse, text, unquote, walk
from .sql import table_access

_STRINGS = ("string_literal", "verbatim_string_literal", "raw_string_literal", "interpolated_string_expression")
_HTTP_ATTRS = {f"Http{m.capitalize()}": m.upper() for m in HTTP_METHODS}
_MAP_VERBS = {f"Map{m.capitalize()}": m.upper() for m in HTTP_METHODS} | {"Map": "ANY", "MapMethods": "ANY"}
_HTTP_CALLS = {
    "GetAsync": "GET",
    "GetStringAsync": "GET",
    "GetStreamAsync": "GET",
    "GetByteArrayAsync": "GET",
    "GetFromJsonAsync": "GET",
    "PostAsync": "POST",
    "PostAsJsonAsync": "POST",
    "PutAsync": "PUT",
    "PutAsJsonAsync": "PUT",
    "PatchAsync": "PATCH",
    "PatchAsJsonAsync": "PATCH",
    "DeleteAsync": "DELETE",
}
# Methods that take SQL text, or a procedure name when the command type says so: EF Core, Dapper.
_SQL_CALLS = {
    "FromSqlRaw", "FromSqlInterpolated", "FromSql", "ExecuteSqlRaw", "ExecuteSqlRawAsync",
    "ExecuteSqlInterpolated", "ExecuteSqlInterpolatedAsync", "ExecuteSql", "ExecuteSqlAsync", "SqlQuery",
    "SqlQueryRaw", "Query", "QueryAsync", "QueryFirst", "QueryFirstAsync", "QueryFirstOrDefault",
    "QueryFirstOrDefaultAsync", "QuerySingle", "QuerySingleAsync", "QuerySingleOrDefault",
    "QuerySingleOrDefaultAsync", "QueryMultiple", "QueryMultipleAsync", "Execute", "ExecuteAsync",
    "ExecuteScalar", "ExecuteScalarAsync", "ExecuteReader", "ExecuteReaderAsync",
}  # fmt: skip
_COMMANDS = re.compile(r"^(Sql|Oracle|Npgsql|MySql|Db2|OleDb|Odbc|Sqlite)?Command$")
_PROC_NAME = re.compile(r"^[A-Za-z_\[][\w$#\[\].]*$")
_EXEC = re.compile(r"^\s*(?:EXEC(?:UTE)?|CALL|BEGIN)\s+([A-Za-z_\[][\w$#\[\].]*)", re.I)
_GRPC_BASE = re.compile(r"^(\w+)\.(\w+)Base$")


def _str(node: ts.Node | None, follow: bool = False, depth: int = 0) -> str | None:
    """A string's value. Literals, interpolations and concatenations that start with a literal are
    read; a variable or field is followed to the string it was initialised with (a URL built in a
    local `var uri = $"{baseUrl}items/{id}"`) when `follow` is set. Anything else becomes {param}."""
    if node is None or depth > 4:
        return None
    if node.type == "identifier":
        bound = _binding(node, text(node)) if follow else None
        return _str(bound, follow, depth + 1) if bound is not None else None
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
        left = _str(node.child_by_field_name("left"), follow, depth + 1)
        if left is None:
            return None
        return left + (_str(node.child_by_field_name("right"), follow, depth + 1) or "{param}")
    if node.type == "interpolated_string_expression":
        out = []
        for part in node.named_children:
            if part.type == "string_content":
                out.append(text(part))
            elif part.type == "interpolation":
                inner = next((c for c in part.named_children if c.type != "interpolation_brace"), None)
                value = _str(inner, follow, depth + 1) if inner is not None and inner.type == "identifier" else None
                out.append(value or "{param}")
        return "".join(out)
    if node.type not in _STRINGS:
        return None
    raw = text(node).lstrip("$@")
    if raw.startswith('"""'):
        return raw.strip('"').strip()
    return unquote(raw)


def _binding(node: ts.Node, name: str) -> ts.Node | None:
    """The initialiser of a local variable in the enclosing method, else of a field in the file."""
    scope = _enclosing_method(node)
    for root in (scope, _root(node)):
        for n in walk(root):
            if n.type == "variable_declarator" and n.named_children and text(n.named_children[0]) == name:
                value = n.named_children[-1] if len(n.named_children) > 1 else None
                if value is not None and value.type == "equals_value_clause":
                    value = value.named_children[0] if value.named_children else None
                return value
    return None


def _root(node: ts.Node) -> ts.Node:
    while node.parent is not None:
        node = node.parent
    return node


def _args(call: ts.Node) -> tuple[list[ts.Node], dict[str, ts.Node]]:
    """Positional argument expressions and named ones (name: value)."""
    arg_list = call.child_by_field_name("arguments") or next(
        (c for c in call.named_children if c.type in ("argument_list", "attribute_argument_list")), None
    )
    positional: list[ts.Node] = []
    named: dict[str, ts.Node] = {}
    if arg_list is None:
        return positional, named
    for a in arg_list.named_children:
        if a.type not in ("argument", "attribute_argument") or not a.named_children:
            continue
        kids = a.named_children
        if len(kids) == 2 and kids[0].type == "identifier" and ":" in text(a)[: len(text(kids[0])) + 2]:
            named[text(kids[0])] = kids[1]
        elif len(kids) == 2 and kids[0].type in ("name_equals", "identifier") and "=" in text(a).split('"', 1)[0]:
            named[text(kids[0]).rstrip("= ").strip()] = kids[1]
        else:
            positional.append(kids[-1])
    return positional, named


def _callee(call: ts.Node) -> tuple[str, str]:
    """(object, method) of an invocation: ("_http", "GetAsync"), ("", "Ok")."""
    fn = call.child_by_field_name("function")
    if fn is None:
        return "", ""
    if fn.type == "member_access_expression":
        name = fn.child_by_field_name("name")
        method = text(name.named_children[0]) if name is not None and name.type == "generic_name" else text(name)
        return text(fn.child_by_field_name("expression")), method
    if fn.type == "generic_name":
        return "", text(fn.named_children[0])
    return "", text(fn)


def _attributes(decl: ts.Node) -> list[tuple[str, ts.Node]]:
    out = []
    for lst in (c for c in decl.children if c.type == "attribute_list"):
        for a in lst.named_children:
            if a.type == "attribute":
                name = text(a.child_by_field_name("name")).rsplit(".", 1)[-1].removesuffix("Attribute")
                out.append((name, a))
    return out


def _join(base: str, sub: str, absolute: bool = True) -> str:
    """Two route templates as one. In attribute routing a template starting with / or ~/ ignores the
    controller's prefix; a minimal API group always applies its prefix."""
    if absolute and sub.startswith(("/", "~/")):
        base, sub = "", sub.lstrip("~")
    parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _bases(cls: ts.Node) -> list[str]:
    bl = next((c for c in cls.children if c.type == "base_list"), None)
    return [text(b) for b in bl.named_children] if bl is not None else []


def _auth(attrs: list[tuple[str, ts.Node]]) -> str | None:
    """Who may call an action, from [AllowAnonymous] and [Authorize(Roles = ..., Policy = ...)]."""
    names = [n for n, _ in attrs]
    if "AllowAnonymous" in names:
        return "anonymous"
    for n, a in attrs:
        if n == "Authorize":
            pos, named = _args(a)
            roles = _str(named.get("Roles"))
            policy = _str(named.get("Policy")) or (_str(pos[0]) if pos else None)
            if roles:
                return "roles: " + ", ".join(r.strip() for r in roles.split(","))
            return f"policy: {policy}" if policy else "authenticated"
    return None


def _controller(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    name = text(cls.child_by_field_name("name"))
    controller = name.removesuffix("Controller").lower()
    attrs = _attributes(cls)
    class_auth = _auth(attrs)
    prefixes = [_str(_args(a)[0][0]) for n, a in attrs if n in ("Route", "RoutePrefix") and _args(a)[0]]
    prefixes = [p for p in prefixes if p is not None] or [""]
    body = cls.child_by_field_name("body")
    if body is None:
        return
    for m in body.named_children:
        if m.type != "method_declaration":
            continue
        action = text(m.child_by_field_name("name"))
        auth = _auth(_attributes(m)) or class_auth
        verbs: list[tuple[str, str]] = []
        route_attr: list[str] = []
        for n, a in _attributes(m):
            pos, named = _args(a)
            value = _str(pos[0]) if pos else _str(named.get("template") or named.get("Template"))
            if n in _HTTP_ATTRS:
                verbs.append((_HTTP_ATTRS[n], value or ""))
            elif n == "Route" and value is not None:
                route_attr.append(value)
        if not verbs and not route_attr:
            continue
        verbs = verbs or [("ANY", "")]
        for method, sub in verbs:
            for prefix in prefixes:
                for extra in route_attr or [""]:
                    route = _join(_join(prefix, extra), sub) if extra else _join(prefix, sub)
                    route = route.replace("[controller]", controller).replace("[action]", action).lower()
                    facts.routes.append(
                        Route(
                            method=method,
                            path=route,
                            framework="aspnet",
                            handler=action,
                            auth=auth,
                            evidence=evidence(path, m),
                        )
                    )


def _class(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    attrs = dict(_attributes(cls))
    name = text(cls.child_by_field_name("name"))
    bases = _bases(cls)
    if cls.type == "interface_declaration":
        if "ServiceContract" in attrs:
            body = cls.child_by_field_name("body")
            ops = [
                text(m.child_by_field_name("name"))
                for m in (body.named_children if body is not None else [])
                if m.type == "method_declaration" and any(n == "OperationContract" for n, _ in _attributes(m))
            ]
            service = name[1:] if re.match(r"^I[A-Z]", name) else name
            facts.soap_services.append(
                SoapService(name=service, interface=name, operations=ops, evidence=evidence(path, cls))
            )
        return
    if (
        name.endswith("Controller")
        or "ApiController" in attrs
        or any(re.search(r"Controller(Base)?$", b) for b in bases)
    ):
        _controller(path, cls, facts)
    for b in bases:
        tail = b.rsplit(".", 2)
        if m := _GRPC_BASE.match(".".join(tail[-2:])):
            body = cls.child_by_field_name("body")
            methods = [
                text(x.child_by_field_name("name"))
                for x in (body.named_children if body is not None else [])
                if x.type == "method_declaration" and "override" in text(x).split("(", 1)[0]
            ]
            facts.grpc_services.append(GrpcService(service=m.group(1), methods=methods, evidence=evidence(path, cls)))
        if c := re.search(r"\bClientBase<\s*I([A-Z]\w*)\s*>", b):  # a WCF proxy (gRPC clients use a class)
            facts.clients.append(Client(kind="soap", target=c.group(1), evidence=evidence(path, cls)))
    if any(b.rsplit(".", 1)[-1] in ("BackgroundService", "IHostedService") for b in bases):
        facts.schedules.append(Schedule(name=name, trigger="background service", evidence=evidence(path, cls)))
    if "Table" in attrs and (pos := _args(attrs["Table"])[0]) and (table := _str(pos[0])):
        facts.entities.append(Entity(name=name, table=table.lower(), evidence=evidence(path, attrs["Table"])))


def _property(path: str, prop: ts.Node, facts: UnitFacts) -> None:
    t = prop.child_by_field_name("type")
    if t is not None and t.type == "generic_name" and text(t.named_children[0]) == "DbSet":
        entity = text(t.named_children[1]).strip("<> ")
        name = text(prop.child_by_field_name("name"))
        facts.entities.append(Entity(name=entity, table=name.lower(), evidence=evidence(path, prop)))


def _sql(path: str, node: ts.Node, sql: str, stored: bool, facts: UnitFacts) -> None:
    """A command's text: a procedure name when the command type says so, else SQL."""
    ev = evidence(path, node)
    if stored and _PROC_NAME.match(sql.strip()):
        facts.clients.append(Client(kind="procedure", target=sql.strip(), evidence=ev))
        return
    if m := _EXEC.match(sql):
        facts.clients.append(Client(kind="procedure", target=m.group(1), evidence=ev))
    for table, access in table_access(sql):
        facts.entities.append(Entity(name=table, table=table.rsplit(".", 1)[-1], access=access, evidence=ev))


def _enclosing_method(node: ts.Node) -> ts.Node:
    n: ts.Node | None = node
    while n is not None and n.type not in ("method_declaration", "constructor_declaration", "local_function_statement"):
        if n.parent is None:
            return n
        n = n.parent
    return n if n is not None else node


def _stored(node: ts.Node) -> bool:
    return "StoredProcedure" in text(_enclosing_method(node))


def _invocation(path: str, call: ts.Node, groups: dict[str, str], facts: UnitFacts) -> None:
    obj, method = _callee(call)
    pos, named = _args(call)
    first = _str(pos[0]) if pos else None
    ev = evidence(path, call)
    owner = obj.rsplit(".", 1)[-1]

    if method in _MAP_VERBS and first is not None and (first.startswith("/") or owner in groups):
        verbs = [_MAP_VERBS[method]]
        if method == "MapMethods" and len(pos) > 1:
            verbs = re.findall(r'"(\w+)"', text(pos[1])) or ["ANY"]
        auth = _chained_auth(call)
        for v in verbs:
            facts.routes.append(
                Route(
                    auth=auth,
                    method=v.upper(),
                    path=_join(groups.get(owner, ""), first, absolute=False).lower(),
                    framework="aspnet",
                    evidence=ev,
                )
            )
        return
    if method in _HTTP_CALLS and pos and (first := _str(pos[0], follow=True)) is not None:
        relative = first.split("?", 1)[0]
        target = first if looks_like_url(first) and not first.startswith("{param}") else None
        if target is None and re.match(r"^\{param\}/[\w]", relative):
            target = relative  # a base URL from elsewhere, then a path
        elif target is None and re.match(r"^[\w.-]+/[\w./{}-]*$", relative):
            target = "/" + relative  # relative to the client's BaseAddress
        if target and not target.startswith(("http://", "https://")):
            target = target.lower()  # ASP.NET Core matches routes without regard to case
        if target:
            facts.clients.append(Client(kind="http", target=target, method=_HTTP_CALLS[method], evidence=ev))
        return
    if method in _SQL_CALLS and (sql := _str(pos[0], follow=True) if pos else _str(named.get("sql"), follow=True)):
        stored = "StoredProcedure" in text(named.get("commandType")) if named.get("commandType") else _stored(call)
        _sql(path, call, sql, stored, facts)
        return
    if method == "ToTable" and first:
        facts.entities.append(Entity(name=first, table=first.lower(), evidence=ev))
        return
    if method in ("ProduceAsync", "Produce") and first:
        facts.topics.append(Topic(name=first, direction="produce", evidence=ev))
        return
    if method == "Subscribe" and pos:
        names = [first] if first else [_str(s) for s in pos[0].named_children if _str(s)] if pos else []
        for n in names:
            if n:
                facts.topics.append(Topic(name=n, direction="consume", evidence=ev))
        return
    if method == "BasicPublish":
        exchange = first or _str(named.get("exchange"))
        key = (_str(pos[1]) if len(pos) > 1 else None) or _str(named.get("routingKey"))
        if exchange or key:
            facts.topics.append(Topic(name=exchange or key or "", direction="produce", system="amqp", evidence=ev))
        return
    if method == "BasicConsume" and (q := first or _str(named.get("queue"))):
        facts.topics.append(Topic(name=q, direction="consume", system="amqp", evidence=ev))
        return
    if method in ("CreateSender", "CreateProcessor", "CreateReceiver", "CreateSessionProcessor") and first:
        direction = "produce" if method == "CreateSender" else "consume"
        facts.topics.append(Topic(name=first, direction=direction, system="azure-servicebus", evidence=ev))
        return
    if method == "AddOrUpdate" and obj.rsplit(".", 1)[-1] == "RecurringJob" and pos:  # Hangfire
        name = first or text(pos[0])[:80]
        cron = _str(pos[-1]) or text(pos[-1])
        facts.schedules.append(Schedule(name=name, trigger=f"cron {cron}", evidence=ev))
        return
    if method == "WithCronSchedule" and first:  # Quartz.NET
        facts.schedules.append(Schedule(name="quartz trigger", trigger=f"cron {first}", evidence=ev))
        return
    if method in ("GetValue", "GetSection", "GetConnectionString") and first and re.search(r"config", obj, re.I):
        key = f"ConnectionStrings:{first}" if method == "GetConnectionString" else first
        facts.config_keys.append(ConfigKey(key=key, evidence=ev))


def _chained_auth(call: ts.Node) -> str | None:
    """app.MapGet(...).RequireAuthorization("admin") or .AllowAnonymous()."""
    n = call.parent
    while n is not None and n.type in ("member_access_expression", "invocation_expression"):
        if n.type == "invocation_expression":
            _, method = _callee(n)
            if method == "AllowAnonymous":
                return "anonymous"
            if method == "RequireAuthorization":
                pos, _ = _args(n)
                policy = _str(pos[0]) if pos else None
                return f"policy: {policy}" if policy else "authenticated"
        n = n.parent
    return None


def _creation(path: str, node: ts.Node, facts: UnitFacts) -> None:
    type_name = text(node.child_by_field_name("type"))
    pos, _ = _args(node)
    ev = evidence(path, node)
    if m := re.match(r"^(?:[\w.]+\.)?(\w+)\.(\w+)Client$", type_name):
        if m.group(2) == m.group(1):  # protoc's nested client: Greeter.GreeterClient
            facts.clients.append(Client(kind="grpc", target=m.group(1), evidence=ev))
        return
    if c := re.match(r"^ChannelFactory<\s*I([A-Z]\w*)\s*>$", type_name):
        facts.clients.append(Client(kind="soap", target=c.group(1), evidence=ev))
        return
    if _COMMANDS.match(type_name.rsplit(".", 1)[-1]) and pos and (sql := _str(pos[0])):
        _sql(path, node, sql, _stored(node), facts)
        return
    if type_name.rsplit(".", 1)[-1] == "HttpRequestMessage" and len(pos) > 1 and (url := _str(pos[1])):
        method = text(pos[0]).rsplit(".", 1)[-1].upper()
        if looks_like_url(url):
            facts.clients.append(Client(kind="http", target=url, method=method, evidence=ev))
        return
    if type_name == "Uri" and pos and (url := _str(pos[0])) and url.startswith(("http://", "https://")):
        facts.clients.append(Client(kind="http", target=url, evidence=ev))


def _assignment(path: str, node: ts.Node, facts: UnitFacts) -> None:
    left = text(node.child_by_field_name("left"))
    if left.rsplit(".", 1)[-1] == "CommandText" and (sql := _str(node.child_by_field_name("right"))):
        _sql(path, node, sql, _stored(node), facts)


def _element_access(path: str, node: ts.Node, facts: UnitFacts) -> None:
    target = text(node.child_by_field_name("expression"))
    if re.search(r"(?i)config", target.rsplit(".", 1)[-1]):
        pos, _ = _args(node) if node.child_by_field_name("arguments") else ([], {})
        if not pos:
            lst = next((c for c in node.named_children if c.type == "bracketed_argument_list"), None)
            pos = [a.named_children[-1] for a in (lst.named_children if lst is not None else []) if a.named_children]
        if pos and (key := _str(pos[0])):
            facts.config_keys.append(ConfigKey(key=key, evidence=evidence(path, node)))


def _groups(root: ts.Node) -> dict[str, str]:
    """Minimal API route groups: var orders = app.MapGroup("/api/orders")."""
    out: dict[str, str] = {}
    for n in walk(root):
        if n.type == "variable_declarator":
            value = n.named_children[-1] if len(n.named_children) > 1 else None
            while value is not None and value.type == "invocation_expression":
                obj, method = _callee(value)
                pos, _ = _args(value)
                if method == "MapGroup":
                    if pos and (prefix := _str(pos[0])):
                        owner = obj.rsplit(".", 1)[-1]
                        out[text(n.named_children[0])] = _join(out.get(owner, ""), prefix, absolute=False)
                    break
                fn = value.child_by_field_name("function")
                value = fn.child_by_field_name("expression") if fn is not None else None
    return out


class CSharpPack:
    languages = ("csharp",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        root = parse("csharp", source)
        groups = _groups(root)
        for node in walk(root):
            if node.type in ("class_declaration", "interface_declaration", "record_declaration"):
                _class(path, node, facts)
            elif node.type == "property_declaration":
                _property(path, node, facts)
            elif node.type == "invocation_expression":
                _invocation(path, node, groups, facts)
            elif node.type == "object_creation_expression":
                _creation(path, node, facts)
            elif node.type == "assignment_expression":
                _assignment(path, node, facts)
            elif node.type == "element_access_expression":
                _element_access(path, node, facts)
        return facts
