"""Java: Spring MVC and WebFlux, JAX-RS, Spring Data and JPA, Kafka, JMS and Rabbit listeners, Feign,
RestTemplate and WebClient, gRPC servers and stubs, @Value config keys, and the J2EE and SOA
estate: EJB 2.x and 3.x beans, @EJB injection and JNDI lookups, JAX-WS services and clients
(generated stubs, Service.create, BindingProvider addresses, Spring-WS, Axis locators), JMS and
IBM MQ queues, and Apache Camel routes. A URL built from a field bound with @Value("${key}") keeps
the key ("${key}/path"), so the join can resolve it from the repo's config."""

from __future__ import annotations

import re

import tree_sitter as ts

from ..models import Client, ConfigKey, EjbBean, Entity, GrpcService, Route, Schedule, SoapService, Topic, UnitFacts
from .base import evidence, looks_like_url, parse, text, unquote, walk
from .endpoints import camel

SPRING_MAPPINGS = {
    "GetMapping": "GET",
    "PostMapping": "POST",
    "PutMapping": "PUT",
    "DeleteMapping": "DELETE",
    "PatchMapping": "PATCH",
    "RequestMapping": "ANY",
}
JAXRS_METHODS = {"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"}
REST_TEMPLATE_CALLS = {
    "getForObject": "GET",
    "getForEntity": "GET",
    "postForObject": "POST",
    "postForEntity": "POST",
    "postForLocation": "POST",
    "put": "PUT",
    "delete": "DELETE",
    "patchForObject": "PATCH",
    "exchange": None,
}
_PLACEHOLDER = re.compile(r"\$\{([^}:]+)(:[^}]*)?\}")


def _join(base: str, sub: str) -> str:
    """A class mapping and a method mapping as one route, always starting with a slash."""
    parts = [p.strip("/") for p in (base, sub) if p and p.strip("/")]
    return "/" + "/".join(parts)


def _values(node: ts.Node, normalize: bool = True) -> list[str]:
    """String values of an annotation element: a literal, an array of literals, or a constant name."""
    if node.type == "string_literal":
        v = unquote(text(node), normalize)
        return [v] if v is not None else []
    if node.type == "element_value_array_initializer":
        out: list[str] = []
        for child in node.named_children:
            out.extend(_values(child, normalize))
        return out
    if node.type in ("field_access", "identifier"):
        return [text(node).rsplit(".", 1)[-1]]
    if node.type == "class_literal":
        return [text(node).removesuffix(".class").rsplit(".", 1)[-1]]
    return []


def annotation_args(annotation: ts.Node, normalize: bool = True) -> dict[str, list[str]]:
    args: dict[str, list[str]] = {}
    arg_list = annotation.child_by_field_name("arguments")
    if arg_list is None:
        return args
    for child in arg_list.named_children:
        if child.type == "element_value_pair":
            key = text(child.child_by_field_name("key"))
            value = child.child_by_field_name("value")
            if value is not None:
                args.setdefault(key, []).extend(_values(value, normalize))
        else:
            args.setdefault("value", []).extend(_values(child, normalize))
    return args


def annotations(decl: ts.Node) -> dict[str, ts.Node]:
    mods = next((c for c in decl.children if c.type == "modifiers"), None)
    found: dict[str, ts.Node] = {}
    if mods is None:
        return found
    for a in mods.named_children:
        if a.type in ("annotation", "marker_annotation"):
            name = text(a.child_by_field_name("name")).rsplit(".", 1)[-1]
            found[name] = a
    return found


def _paths(args: dict[str, list[str]]) -> list[str]:
    return args.get("value") or args.get("path") or [""]


def _class_routes(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(cls)
    body = cls.child_by_field_name("body")
    if body is None:
        return
    feign = anns.get("FeignClient")
    feign_url = None
    if feign is not None:
        args = annotation_args(feign)
        url = (annotation_args(feign, normalize=False).get("url") or [None])[0]
        if url:  # a fixed URL, often from config: calls go there, not through discovery
            feign_url = url.rstrip("/")
        else:
            name = (args.get("name") or args.get("value") or ["unknown"])[0]
            facts.clients.append(Client(kind="feign", target=name, evidence=evidence(path, feign)))
    bases = [""]
    if "RequestMapping" in anns:
        bases = _paths(annotation_args(anns["RequestMapping"]))
    elif "Path" in anns:
        bases = _paths(annotation_args(anns["Path"]))
    for member in body.named_children:
        if member.type != "method_declaration":
            continue
        manns = annotations(member)
        handler = f"{text(cls.child_by_field_name('name'))}.{text(member.child_by_field_name('name'))}"
        auth = _auth(manns) or _auth(anns)
        for name, verb in SPRING_MAPPINGS.items():
            if name not in manns:
                continue
            args = annotation_args(manns[name])
            methods = [m.upper() for m in args.get("method", [])] or [verb]
            for base in bases:
                for sub in _paths(args):
                    for m in methods:
                        route_path = _join(base, sub)
                        if feign is not None:
                            target = f"{feign_url}{route_path}" if feign_url else route_path
                            facts.clients.append(
                                Client(kind="http", target=target, method=m, evidence=evidence(path, manns[name]))
                            )
                        else:
                            facts.routes.append(
                                Route(
                                    method=m,
                                    path=route_path,
                                    framework="spring",
                                    handler=handler,
                                    auth=auth,
                                    evidence=evidence(path, manns[name]),
                                )
                            )
        jax_verbs = [v for v in JAXRS_METHODS if v in manns]
        if jax_verbs and ("Path" in manns or "Path" in anns):
            subs = _paths(annotation_args(manns["Path"])) if "Path" in manns else [""]
            for base in bases:
                for sub in subs:
                    for v in jax_verbs:
                        facts.routes.append(
                            Route(
                                method=v,
                                path=_join(base, sub),
                                framework="jax-rs",
                                handler=handler,
                                auth=auth,
                                evidence=evidence(path, manns[v]),
                            )
                        )


_ROLE = re.compile(r"has(?:Any)?(?:Role|Authority)\(([^)]*)\)")


def _auth(anns: dict[str, ts.Node]) -> str | None:
    """Who may call a handler, from Spring Security and Jakarta annotations on it or its class."""
    if "PermitAll" in anns:
        return "anonymous"
    if "DenyAll" in anns:
        return "nobody"
    for name in ("RolesAllowed", "Secured"):
        if name in anns:
            roles = [r.removeprefix("ROLE_") for r in annotation_args(anns[name]).get("value", [])]
            return "roles: " + ", ".join(roles) if roles else "authenticated"
    if "PreAuthorize" in anns:
        expr = " ".join(annotation_args(anns["PreAuthorize"], normalize=False).get("value", []))
        if "permitAll" in expr:
            return "anonymous"
        roles = [r.strip(" '\"").removeprefix("ROLE_") for m in _ROLE.finditer(expr) for r in m.group(1).split(",")]
        return "roles: " + ", ".join(roles) if roles else f"expression: {expr[:80]}" if expr else "authenticated"
    return None


_EJB_TIMER_FIELDS = ("second", "minute", "hour", "dayOfWeek", "dayOfMonth", "month", "year")
_JDBC_CALL = re.compile(r"\bcall\s+([A-Za-z_][\w$#.]*)", re.I)


def _procedure_call(path: str, node: ts.Node, name: str, facts: UnitFacts) -> None:
    facts.clients.append(Client(kind="procedure", target=name, evidence=evidence(path, node)))


def _entity(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(cls)
    if "NamedStoredProcedureQuery" in anns:
        for proc in annotation_args(anns["NamedStoredProcedureQuery"]).get("procedureName", []):
            _procedure_call(path, anns["NamedStoredProcedureQuery"], proc, facts)
    if "Entity" not in anns and "Document" not in anns:
        return
    name = text(cls.child_by_field_name("name"))
    table = name.lower()
    if "Table" in anns:
        table = (annotation_args(anns["Table"]).get("name") or [table])[0]
    facts.entities.append(Entity(name=name, table=table, evidence=evidence(path, anns.get("Entity") or cls)))


def _grpc_server(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    sup = cls.child_by_field_name("superclass")
    if sup is None:
        return
    m = re.search(r"(\w+)Grpc\.(\w+)ImplBase", text(sup))
    if m:
        body = cls.child_by_field_name("body")
        methods = []
        if body is not None:
            methods = [
                text(c.child_by_field_name("name")) for c in body.named_children if c.type == "method_declaration"
            ]
        facts.grpc_services.append(GrpcService(service=m.group(1), methods=methods, evidence=evidence(path, cls)))


_EJB_KINDS = {
    "Stateless": "stateless",
    "Stateful": "stateful",
    "Singleton": "singleton",
    "MessageDriven": "message-driven",
}
_EJB2 = {"SessionBean": "session", "EntityBean": "entity", "MessageDrivenBean": "message-driven"}
_NOT_BUSINESS = {"SessionBean", "EntityBean", "MessageDrivenBean", "MessageListener", "Serializable", "TimedObject"}
_DESTINATION = re.compile(r'propertyName\s*=\s*"destination(?:Lookup)?"\s*,\s*propertyValue\s*=\s*"([^"]+)"')


def _interfaces(cls: ts.Node) -> list[str]:
    node = cls.child_by_field_name("interfaces")
    if node is None:
        return []
    names = re.findall(r"[A-Za-z_][\w.]*", re.sub(r"<[^>]*>", "", text(node).replace("implements", " ")))
    return [n.rsplit(".", 1)[-1] for n in names]


def _ejb(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    if cls.type != "class_declaration":
        return
    anns = annotations(cls)
    name = text(cls.child_by_field_name("name"))
    implemented = _interfaces(cls)
    marker = next((a for a in _EJB_KINDS if a in anns), None)
    kind = _EJB_KINDS[marker] if marker else next((_EJB2[i] for i in implemented if i in _EJB2), None)
    if kind is None:
        return
    interfaces = [i for i in implemented if i not in _NOT_BUSINESS]
    jndi: list[str] = []
    bean_name = name
    if marker:
        args = annotation_args(anns[marker], normalize=False)
        bean_name = (args.get("name") or [name])[0]
        jndi += args.get("mappedName", []) + args.get("lookup", [])
    for a in ("Remote", "Local", "RemoteHome", "LocalHome"):
        if a in anns:
            interfaces += annotation_args(anns[a]).get("value", [])
    ev = evidence(path, anns[marker] if marker else cls)
    facts.ejbs.append(EjbBean(name=bean_name, kind=kind, interfaces=sorted(set(interfaces)), jndi=jndi, evidence=ev))
    if kind == "message-driven" and marker:
        for dest in _DESTINATION.findall(text(anns[marker])):
            facts.topics.append(
                Topic(name=re.sub(r"^java:comp/env/", "", dest), direction="consume", system="jms", evidence=ev)
            )


def _soap(path: str, cls: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(cls)
    name = text(cls.child_by_field_name("name"))
    if "WebServiceClient" in anns:  # a generated client: the code calls this service
        args = annotation_args(anns["WebServiceClient"], normalize=False)
        wsdl = (args.get("wsdlLocation") or [""])[0]
        target = wsdl.split("?", 1)[0] if wsdl.startswith("http") else (args.get("name") or [name])[0]
        facts.clients.append(Client(kind="soap", target=target, evidence=evidence(path, anns["WebServiceClient"])))
        return
    sup = cls.child_by_field_name("superclass")
    if name.endswith("ServiceLocator") or (sup is not None and text(sup).endswith("client.Service")):  # Axis 1
        facts.clients.append(Client(kind="soap", target=name.removesuffix("Locator"), evidence=evidence(path, cls)))
        return
    if "WebService" not in anns or cls.type != "class_declaration":
        return  # an annotated interface is a service endpoint interface, provider's or client's
    args = annotation_args(anns["WebService"])
    body = cls.child_by_field_name("body")
    ops = []
    if body is not None:
        methods = [m for m in body.named_children if m.type == "method_declaration"]
        marked = [m for m in methods if "WebMethod" in annotations(m)]
        for m in marked or methods:
            mods = next((c for c in m.children if c.type == "modifiers"), None)
            if marked or (mods is not None and "public" in text(mods).split()):
                ops.append(text(m.child_by_field_name("name")))
    interface = (args.get("endpointInterface") or [None])[0]
    facts.soap_services.append(
        SoapService(
            name=(args.get("serviceName") or args.get("name") or [name])[0],
            port=(args.get("portName") or [None])[0],
            interface=interface.rsplit(".", 1)[-1] if interface else None,
            operations=ops,
            evidence=evidence(path, anns["WebService"]),
        )
    )


def _injections(path: str, field: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(field)
    ftype = field.child_by_field_name("type")
    type_name = re.sub(r"<.*", "", text(ftype)).rsplit(".", 1)[-1] if ftype is not None else ""
    if "EJB" in anns:
        args = annotation_args(anns["EJB"], normalize=False)
        target = (args.get("lookup") or args.get("mappedName") or args.get("beanName") or [type_name])[0]
        facts.clients.append(Client(kind="ejb", target=target, evidence=evidence(path, anns["EJB"])))
    if "WebServiceRef" in anns:
        args = annotation_args(anns["WebServiceRef"], normalize=False)
        wsdl = (args.get("wsdlLocation") or [""])[0]
        target = wsdl.split("?", 1)[0] if wsdl.startswith("http") else (args.get("value") or [type_name])[0]
        facts.clients.append(Client(kind="soap", target=target, evidence=evidence(path, anns["WebServiceRef"])))
    if "Resource" in anns and type_name in ("Queue", "Topic", "Destination"):
        args = annotation_args(anns["Resource"], normalize=False)
        dest = (args.get("lookup") or args.get("mappedName") or args.get("name") or [None])[0]
        if dest:
            facts.topics.append(
                Topic(
                    name=re.sub(r"^java:comp/env/", "", dest),
                    direction="produce",
                    system="jms",
                    evidence=evidence(path, anns["Resource"]),
                )
            )


def value_bindings(root: ts.Node) -> dict[str, str]:
    """Fields and parameters bound to config keys with @Value("${key}")."""
    out: dict[str, str] = {}
    for node in walk(root):
        if node.type not in ("field_declaration", "formal_parameter"):
            continue
        anns = annotations(node)
        if "Value" not in anns:
            continue
        keys = [
            m.group(1)
            for raw in annotation_args(anns["Value"], normalize=False).get("value", [])
            for m in _PLACEHOLDER.finditer(raw)
        ]
        if not keys:
            continue
        if node.type == "formal_parameter":
            out[text(node.child_by_field_name("name"))] = keys[0]
        else:
            for d in node.named_children:
                if d.type == "variable_declarator":
                    out[text(d.child_by_field_name("name"))] = keys[0]
    return out


def _listeners(path: str, method: ts.Node, facts: UnitFacts) -> None:
    anns = annotations(method)
    name = text(method.child_by_field_name("name"))
    if "Scheduled" in anns:  # Spring
        source = text(anns["Scheduled"])
        cron = annotation_args(anns["Scheduled"], normalize=False).get("cron")
        rate = re.search(r"\b(fixedRate|fixedDelay)(?:String)?\s*=\s*\"?([\w.${}:]+)", source)
        trigger = f"cron {cron[0]}" if cron else f"every {rate.group(2)} ms" if rate else "scheduled"
        facts.schedules.append(Schedule(name=name, trigger=trigger, evidence=evidence(path, anns["Scheduled"])))
    for ejb in ("Schedule", "Schedules"):  # EJB timers: @Schedule(hour = "2", minute = "30")
        if ejb in anns:
            args = annotation_args(anns[ejb], normalize=False)
            parts = [f"{k}={v[0]}" for k, v in args.items() if k in _EJB_TIMER_FIELDS and v]
            trigger = "timer " + (" ".join(parts) or "default")
            facts.schedules.append(Schedule(name=name, trigger=trigger, evidence=evidence(path, anns[ejb])))
    for name, system, key in (
        ("KafkaListener", "kafka", "topics"),
        ("JmsListener", "jms", "destination"),
        ("RabbitListener", "amqp", "queues"),
    ):
        if name in anns:
            args = annotation_args(anns[name])
            for topic in args.get(key, []) + (args.get("value", []) if name == "KafkaListener" else []):
                facts.topics.append(
                    Topic(name=topic, direction="consume", system=system, evidence=evidence(path, anns[name]))
                )
    if "Procedure" in anns:  # Spring Data JPA
        args = annotation_args(anns["Procedure"])
        for proc in (args.get("procedureName") or args.get("value") or args.get("name") or [])[:1]:
            _procedure_call(path, anns["Procedure"], proc, facts)
    if "Value" in anns:
        for raw in annotation_args(anns["Value"], normalize=False).get("value", []):
            for m in _PLACEHOLDER.finditer(raw):
                facts.config_keys.append(ConfigKey(key=m.group(1), evidence=evidence(path, anns["Value"])))


def _concat_parts(node: ts.Node) -> list[ts.Node]:
    if node.type == "binary_expression" and text(node.child_by_field_name("operator")) == "+":
        return _concat_parts(node.child_by_field_name("left")) + _concat_parts(node.child_by_field_name("right"))
    if node.type == "parenthesized_expression" and node.named_children:
        return _concat_parts(node.named_children[0])
    return [node]


def _bound(node: ts.Node, bindings: dict[str, str]) -> str | None:
    """`${key}` when the node is a field or parameter bound with @Value("${key}")."""
    name = text(node)
    if node.type == "field_access" and name.startswith("this."):
        name = name[5:]
    elif node.type != "identifier":
        return None
    return f"${{{bindings[name]}}}" if name in bindings else None


def _url_arg(node: ts.Node | None, bindings: dict[str, str] | None = None) -> str | None:
    """A URL argument: a literal, or a concatenation like `host + "/owners/" + id + "/pets"`.
    A leading field bound to a config key becomes `${key}`; any other leading non-literal is the
    base URL (dropped); later ones are path parameters."""
    if node is None:
        return None
    bindings = bindings or {}
    if node.type == "string_literal":
        return unquote(text(node))
    if node.type in ("identifier", "field_access"):
        return _bound(node, bindings)
    if node.type != "binary_expression":
        return None
    parts = _concat_parts(node)
    lead = _bound(parts[0], bindings)
    out: list[str] = []
    for i, part in enumerate(parts):
        if part.type == "string_literal":
            out.append(unquote(text(part)) or "")
        elif i == 0 and lead:
            out.append(lead)
        elif i > 0:
            out.append("{param}")
    if not any(p.type == "string_literal" for p in parts) and not lead:
        return None
    joined = "".join(out).split("?", 1)[0]
    if parts[0].type != "string_literal" and not lead and not joined.startswith("/"):
        joined = "/" + joined
    return joined


_NOT_PORTS = {"getServerPort", "getLocalPort", "getRemotePort", "getDefaultPort", "getProxyPort", "getPort"}
_JMS_SEND = {"send", "convertAndSend", "sendAndReceive", "convertSendAndReceive"}
_CAMEL = {"from": "from", "to": "to", "toD": "to", "toF": "to", "wireTap": "to", "enrich": "to", "pollEnrich": "from"}
_WS_SEND = ("marshalSendAndReceive", "sendSourceAndReceive", "sendAndReceive", "sendSourceAndReceiveToResult")
_QNAME = re.compile(r'QName\(\s*"[^"]*"\s*,\s*"([^"]+)"')
_NEW_URL = re.compile(r'new\s+URL\(\s*"(https?://[^"]+)"')


def _jndi(path: str, call: ts.Node, name: str, facts: UnitFacts) -> None:
    """A JNDI lookup: an EJB, a JMS destination, or (ignored) a datasource or factory."""
    low = name.lower()
    bare = re.sub(r"^java:comp/env/", "", name)
    if "jdbc/" in low or "connectionfactory" in low or low.endswith(("factory", "datasource", "/ds")):
        return
    if re.match(r"^java:comp/[A-Z]", name) or any(p in low for p in ("concurrent/", "mail/", "/url/", "env/url")):
        return  # platform objects (UserTransaction, BeanManager), executors, mail sessions, URL resources
    if "jms/" in low or "queue" in low or "topic" in low:
        facts.topics.append(Topic(name=bare, direction="produce", system="jms", evidence=evidence(path, call)))
        return
    facts.clients.append(Client(kind="ejb", target=name, evidence=evidence(path, call)))


def _invocation(path: str, call: ts.Node, facts: UnitFacts, bindings: dict[str, str] | None = None) -> None:
    name = text(call.child_by_field_name("name"))
    obj = text(call.child_by_field_name("object")).lower()
    args = call.child_by_field_name("arguments")
    first = args.named_children[0] if args is not None and args.named_children else None
    second = args.named_children[1] if args is not None and len(args.named_children) > 1 else None
    first_str = unquote(text(first)) if first is not None and first.type == "string_literal" else None
    first_url = _url_arg(first, bindings)
    args_text = text(args) if args is not None else ""
    ev = evidence(path, call)

    if name == "lookup" and first_str:
        _jndi(path, call, first_str, facts)
        return
    raw_first = unquote(text(first), normalize=False) if first is not None and first.type == "string_literal" else None
    if name == "cronSchedule" and first_str:  # Quartz: CronScheduleBuilder.cronSchedule("0 0 2 * * ?")
        facts.schedules.append(
            Schedule(name="quartz trigger", trigger=f"cron {first_str}", evidence=evidence(path, call))
        )
        return
    if name == "prepareCall" and raw_first and (m := _JDBC_CALL.search(raw_first)):  # "{call pkg.proc(?)}"
        _procedure_call(path, call, m.group(1), facts)
        return
    if name in ("withProcedureName", "withFunctionName", "createStoredProcedureQuery") and first_str:
        catalog = re.search(r'withCatalogName\(\s*"([^"]+)"', text(call.child_by_field_name("object")))
        _procedure_call(path, call, f"{catalog.group(1)}.{first_str}" if catalog else first_str, facts)
        return
    if name in _JMS_SEND and "jms" in obj and first_str:
        facts.topics.append(Topic(name=first_str, direction="produce", system="jms", evidence=ev))
        return
    if name in ("convertAndSend", "send") and "rabbit" in obj and first_str:
        facts.topics.append(Topic(name=first_str, direction="produce", system="amqp", evidence=ev))
        return
    if name in ("createQueue", "createTopic") and first_str:
        facts.topics.append(Topic(name=first_str, direction="produce", system="jms", evidence=ev))
        return
    if name == "accessQueue" and first_str:  # IBM MQ classes for Java
        direction = "consume" if "MQOO_INPUT" in args_text or "MQOO_BROWSE" in args_text else "produce"
        facts.topics.append(Topic(name=first_str, direction=direction, system="ibm-mq", evidence=ev))
        return
    if name in _CAMEL and first_str and re.match(r"^[a-z][a-z0-9+-]*:", first_str):
        facts.extend(camel(first_str, _CAMEL[name], ev))
        return
    if name == "create" and obj.endswith("service") and "QName" in args_text:
        url, qname = _NEW_URL.search(args_text), _QNAME.search(args_text)
        target = url.group(1).split("?", 1)[0] if url else qname.group(1) if qname else None
        if target:
            facts.clients.append(Client(kind="soap", target=target, evidence=ev))
        return
    if (
        name.startswith(_WS_SEND)
        and ("webservice" in obj or "template" in obj)
        and first_url
        and looks_like_url(first_url)
    ):
        facts.clients.append(Client(kind="soap", target=first_url, evidence=ev))
        return
    if name == "put" and "ENDPOINT_ADDRESS_PROPERTY" in args_text:
        address = _url_arg(second, bindings)
        if address and looks_like_url(address):
            facts.clients.append(Client(kind="soap", target=address, evidence=ev))
        return
    if name == "call" and "soap" in obj:
        address = _url_arg(second, bindings)
        if address and looks_like_url(address):
            facts.clients.append(Client(kind="soap", target=address, evidence=ev))
        return
    if re.fullmatch(r"get(\w+)Port", name) and name not in _NOT_PORTS and ("service" in obj or obj.startswith("new ")):
        # A generated JAX-WS stub: new OrderService().getOrderServicePort(), or service.getXPort()
        facts.clients.append(Client(kind="soap", target=name[3:-4], evidence=ev))
        return

    if name in REST_TEMPLATE_CALLS and ("rest" in obj or "template" in obj) and first_url and looks_like_url(first_url):
        first_str = first_url
        method = REST_TEMPLATE_CALLS[name]
        if method is None and args is not None and len(args.named_children) > 1:
            method = text(args.named_children[1]).rsplit(".", 1)[-1].upper() or None
        facts.clients.append(Client(kind="http", target=first_str, method=method, evidence=ev))
    elif name == "uri" and first_url and looks_like_url(first_url):
        first_str = first_url
        verb = None
        inner = call.child_by_field_name("object")
        if inner is not None and inner.type == "method_invocation":
            verb = text(inner.child_by_field_name("name")).upper() or None
        facts.clients.append(Client(kind="http", target=first_str, method=verb, evidence=evidence(path, call)))
    elif name == "send" and "kafka" in obj and first_str:
        facts.topics.append(Topic(name=first_str, direction="produce", evidence=evidence(path, call)))
    elif name in ("newBlockingStub", "newStub", "newFutureStub"):
        m = re.search(r"(\w+)Grpc$", text(call.child_by_field_name("object")))
        if m:
            facts.clients.append(Client(kind="grpc", target=m.group(1), evidence=evidence(path, call)))
    elif name in ("getProperty", "getRequiredProperty") and "env" in obj and first_str:
        facts.config_keys.append(ConfigKey(key=first_str, evidence=evidence(path, call)))


class JavaPack:
    languages = ("java",)

    def facts(self, path: str, source: bytes) -> UnitFacts:
        facts = UnitFacts()
        root = parse("java", source)
        bindings = value_bindings(root)
        for node in walk(root):
            if node.type in ("class_declaration", "interface_declaration"):
                _class_routes(path, node, facts)
                _entity(path, node, facts)
                _grpc_server(path, node, facts)
                _ejb(path, node, facts)
                _soap(path, node, facts)
            elif node.type in ("method_declaration", "field_declaration"):
                _listeners(path, node, facts)
                if node.type == "field_declaration":
                    _injections(path, node, facts)
            elif node.type == "method_invocation":
                _invocation(path, node, facts, bindings)
        return facts
