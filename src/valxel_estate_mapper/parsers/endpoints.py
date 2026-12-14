"""Turning connection strings into the name of the system they point at.

Used for values in config files and deployment descriptors (JDBC URLs, broker URLs, SOAP
addresses, app-server provider URLs, bare host keys) and for Apache Camel endpoint URIs. Only what
names the system is kept: scheme, host, port, database or service name, and an HTTP path. User
names, passwords, query strings and options are dropped and never stored."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from ..models import Client, ConfigEndpoint, Evidence, Route, SoapService, Topic, UnitFacts

LOOPBACK = {"localhost", "127.0.0.1", "0.0.0.0", "::1", "[::1]", "host.docker.internal"}
_PLACEHOLDER = re.compile(r"^\$\{([^}:]+)(?::([^}]*))?\}$")
_HOSTLIKE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*(:\d{1,5})?$")
_CONNAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9.-]*)\((\d{1,5})\)")  # IBM MQ "host(1414)"

_JDBC_SYSTEMS = {
    "sqlserver": "mssql",
    "jtds:sqlserver": "mssql",
    "postgresql": "postgresql",
    "mysql": "mysql",
    "mariadb": "mariadb",
    "db2": "db2",
    "as400": "as400",
    "informix-sqli": "informix",
    "sybase:tds": "sybase",
    "oracle:thin": "oracle",
    "oracle:oci": "oracle",
}
_EMBEDDED = ("h2:", "hsqldb:", "derby:", "sqlite:", "tc:")  # in-process or test containers

_BROKER_KEYS = ("jms", "broker", "mq", "activemq", "amq", "artemis", "queue")


def _port(text: str | None) -> int | None:
    return int(text) if text and text.isdigit() and int(text) < 65536 else None


def parse_jdbc(url: str) -> tuple[str, str, int | None, str | None] | None:
    """(system, host, port, database or service) from a JDBC URL, or None for embedded databases
    and URLs that don't name a host."""
    body = url[5:]
    low = body.lower()
    if low.startswith(_EMBEDDED):
        return None
    if low.startswith(("oracle:thin:", "oracle:oci:")):
        rest = body.split("@", 1)[1] if "@" in body else ""
        if "(" in rest:  # a TNS descriptor
            host = re.search(r"HOST\s*=\s*([^)\s]+)", rest, re.I)
            port = re.search(r"PORT\s*=\s*(\d+)", rest, re.I)
            name = re.search(r"(?:SERVICE_NAME|SID)\s*=\s*([^)\s]+)", rest, re.I)
            if not host:
                return None
            return "oracle", host.group(1), _port(port.group(1) if port else None), name.group(1) if name else None
        rest = rest.removeprefix("//")
        m = re.match(r"([^:/]+)(?::(\d+))?(?:[:/](.+))?$", rest)
        if not m:
            return None
        return "oracle", m.group(1), _port(m.group(2)), m.group(3)
    system = next((v for k, v in _JDBC_SYSTEMS.items() if low.startswith(k + ":")), None)
    if system is None:
        system = low.split(":", 1)[0] or None
        if system is None:
            return None
    if system == "sybase":
        m = re.search(r"tds:([^:/]+):(\d+)(?:/(\w+))?", body, re.I)
        return ("sybase", m.group(1), _port(m.group(2)), m.group(3)) if m else None
    i = body.find("//")
    if i < 0:
        return None
    rest = body[i + 2 :]
    authority = re.split(r"[/;?]", rest, maxsplit=1)[0]
    if "@" in authority:  # user:password@host
        rest = rest[rest.index("@") + 1 :]
    m = re.match(r"([^/;?:\\,]+)(?:\\[^/;?:]*)?(?::(\d+))?([/;?].*)?$", rest)
    if not m:
        return None
    host, port, tail = m.group(1), m.group(2), m.group(3) or ""
    name = None
    if system == "mssql":
        db = re.search(r"(?:databaseName|database)=([^;]+)", rest, re.I)
        name = db.group(1) if db else None
    elif tail.startswith("/"):
        name = re.split(r"[?;:/]", tail[1:], maxsplit=1)[0] or None
    return system, host, _port(port), name


def _resolve(value: str) -> str | None:
    """A `${VAR:default}` value becomes its default; one with no default names nothing here."""
    m = _PLACEHOLDER.match(value)
    if not m:
        return value
    return m.group(2) or None


def _kind_from_key(key: str) -> tuple[str, str | None]:
    k = key.lower()
    if any(w in k for w in ("jdbc", "datasource", "database", "db.", "db_", ".db", "dbhost")):
        return "database", None
    if any(w in k for w in ("smtp", "mail")):
        return "mail", "smtp"
    if "ldap" in k or "directory" in k:
        return "directory", "ldap"
    if "ftp" in k:
        return "file", "sftp" if "sftp" in k else "ftp"
    if "kafka" in k:
        return "messaging", "kafka"
    if "rabbit" in k or "amqp" in k:
        return "messaging", "rabbitmq"
    if "ibm" in k or re.search(r"(^|[._-])mq([._-]|$)", k) or "queuemanager" in k or "conname" in k:
        return "messaging", "ibm-mq"
    if any(w in k for w in _BROKER_KEYS):
        return "messaging", "activemq"
    if "wsdl" in k or "soap" in k:
        return "soap", None
    return "http", None


def endpoint_from(key: str, value: object, evidence: Evidence, profile: str | None = None) -> ConfigEndpoint | None:
    if not isinstance(value, str | int) or isinstance(value, bool):
        return None
    raw = _resolve(str(value).strip())
    if not raw or len(raw) > 2000 or " " in raw.strip():
        return None
    low = raw.lower()
    k = key.lower()
    common = {"key": key, "evidence": evidence, "profile": profile}

    def make(kind: str, host: str | None, **kw) -> ConfigEndpoint | None:
        if not host or host.lower() in LOOPBACK or "${" in host or "{" in host:
            return None
        return ConfigEndpoint(kind=kind, host=host.lower(), **common, **kw)

    if low.startswith("jdbc:"):
        parsed = parse_jdbc(raw)
        if parsed is None:
            return None
        system, host, port, name = parsed
        return make("database", host, system=system, scheme="jdbc", port=port, name=name)
    if low.startswith("failover:("):
        raw = raw[len("failover:(") :].split(",", 1)[0].rstrip(")")
        low = raw.lower()
    if "://" in low:
        scheme = low.split("://", 1)[0]
        try:
            u = urlsplit(raw)
            host, port = u.hostname, u.port
        except ValueError:
            return None
        path = u.path or None
        if scheme in ("http", "https"):
            is_soap = "wsdl" in low or "wsdl" in k or "soap" in k
            return make("soap" if is_soap else "http", host, scheme=scheme, port=port, path=path)
        if scheme in ("mongodb", "mongodb+srv"):
            return make(
                "database", host, system="mongodb", scheme=scheme, port=port, name=(path or "/").strip("/") or None
            )
        if scheme in ("redis", "rediss"):
            return make("database", host, system="redis", scheme=scheme, port=port)
        if scheme in ("amqp", "amqps"):
            return make("messaging", host, system="rabbitmq", scheme=scheme, port=port)
        if scheme in ("tcp", "ssl", "nio", "stomp", "mqtt", "openwire") and any(
            w in k for w in _BROKER_KEYS + ("url",)
        ):
            return make("messaging", host, system=_kind_from_key(key)[1] or "activemq", scheme=scheme, port=port)
        if scheme in ("t3", "t3s", "iiop", "iiops", "jnp", "remote+http", "remote+https", "http-remoting"):
            system = (
                "weblogic" if scheme.startswith("t3") else "jboss" if "remot" in scheme or scheme == "jnp" else "corba"
            )
            return make("ejb", host, system=system, scheme=scheme, port=port)
        if scheme in ("ldap", "ldaps"):
            return make("directory", host, system="ldap", scheme=scheme, port=port)
        if scheme in ("smtp", "smtps"):
            return make("mail", host, system="smtp", scheme=scheme, port=port)
        if scheme in ("sftp", "ftp", "ftps"):
            return make("file", host, system=scheme, scheme=scheme, port=port)
        return None
    if low.startswith("corbaloc:"):
        m = re.search(r"corbaloc:(?:iiop:)?(?:[\d.]+@)?([^:/,]+)(?::(\d+))?", raw, re.I)
        return make("ejb", m.group(1), system="corba", scheme="corbaloc", port=_port(m.group(2))) if m else None
    if ("bootstrap" in k or "brokers" in k) and _HOSTLIKE.match(raw.split(",", 1)[0]):
        host, _, port = raw.split(",", 1)[0].partition(":")
        return make("messaging", host, system="kafka", port=_port(port))
    conname = _CONNAME.match(raw)
    if conname and ("conname" in k or "mq" in k):
        return make("messaging", conname.group(1), system="ibm-mq", port=_port(conname.group(2)))
    if re.search(r"(host|hostname|server|address|endpoint)$", k.replace("-", "").replace("_", "")) and _HOSTLIKE.match(
        raw
    ):
        if raw.replace(".", "").replace(":", "").isdigit() and raw.count(".") != 3:
            return None  # a port or a number, not a host
        host, _, port = raw.partition(":")
        if host.isdigit():
            return None
        kind, system = _kind_from_key(key)
        return make(kind, host, system=system, port=_port(port))
    return None


_MESSAGING = {
    "jms": "jms",
    "activemq": "activemq",
    "amqp": "amqp",
    "sjms": "jms",
    "sjms2": "jms",
    "ibmmq": "ibm-mq",
    "wmq": "ibm-mq",
    "rabbitmq": "rabbitmq",
    "spring-rabbitmq": "rabbitmq",
    "kafka": "kafka",
    "paho": "mqtt",
    "mqtt": "mqtt",
    "aws2-sqs": "aws-sqs",
    "aws-sqs": "aws-sqs",
}
_HTTP_SCHEMES = {"http", "https", "http4", "https4", "netty-http", "netty4-http", "undertow", "jetty", "vertx-http"}


def camel(uri: str, direction: str, evidence: Evidence) -> UnitFacts:
    """Facts from one Apache Camel (or Spring Integration-style) endpoint URI: `from` consumes or
    serves, `to` produces or calls."""
    facts = UnitFacts()
    uri = uri.strip()
    if ":" not in uri or "{{" in uri:
        return facts
    scheme, rest = uri.split(":", 1)
    scheme = scheme.lower()
    rest_no_opts = rest.split("?", 1)[0]
    if scheme in _MESSAGING:
        dest = re.sub(r"^(queue|topic):", "", rest_no_opts.lstrip("/"))
        if dest:
            topic_dir = "consume" if direction == "from" else "produce"
            facts.topics.append(Topic(name=dest, direction=topic_dir, system=_MESSAGING[scheme], evidence=evidence))
    elif scheme in _HTTP_SCHEMES or scheme in ("rest", "servlet", "platform-http"):
        if direction == "from":
            path = "/" + rest_no_opts.split("://", 1)[-1].split("/", 1)[-1] if "://" in rest_no_opts else rest_no_opts
            path = "/" + path.strip("/").replace(":", "/") if scheme == "rest" else "/" + path.lstrip("/")
            facts.routes.append(Route(method="ANY", path=path, framework="camel", evidence=evidence))
        else:
            url = rest_no_opts if rest_no_opts.startswith("//") else "//" + rest_no_opts.lstrip("/")
            proto = "https" if scheme.startswith("https") else "http"
            facts.clients.append(Client(kind="http", target=f"{proto}:{url}", evidence=evidence))
    elif scheme in ("cxf", "spring-ws"):
        target = rest_no_opts.removeprefix("bean:").removeprefix("//")
        if direction == "from":
            name = target.rsplit("/", 1)[-1] or target
            facts.soap_services.append(
                SoapService(name=name, address="/" + target.split("/", 3)[-1], evidence=evidence)
            )
        else:
            if not target.startswith("http") and "/" in target:
                target = "http://" + target
            facts.clients.append(Client(kind="soap", target=target, evidence=evidence))
    elif scheme in ("sftp", "ftp", "ftps", "smtp", "smtps", "imap", "imaps", "pop3"):
        ep = endpoint_from(
            f"camel {scheme}",
            f"{scheme if scheme not in ('imap', 'imaps', 'pop3') else 'smtp'}://{rest_no_opts.lstrip('/')}",
            evidence,
        )
        if ep is not None:
            facts.config_endpoints.append(ep)
    return facts


_ADO_HOST_KEYS = ("server", "data source", "datasource", "host", "address", "addr", "network address")
_ADO_DB_KEYS = ("database", "initial catalog")
_DESCRIPTOR_PART = {k: re.compile(rf"\({k}\s*=\s*([^)\s]+)\)", re.I) for k in ("HOST", "PORT", "SERVICE_NAME", "SID")}


def ado_endpoint(
    key: str, value: object, evidence: Evidence, profile: str | None = None, provider: str | None = None
) -> ConfigEndpoint | None:
    """An ADO.NET connection string ("Server=db1;Database=Orders;User Id=...") as the database it
    names. Credentials and options are never kept. Oracle descriptors and EZConnect are read too."""
    if not isinstance(value, str) or "=" not in value:
        return None
    parts: dict[str, str] = {}
    for item in value.split(";"):
        k, sep, v = item.partition("=")
        if sep:
            parts[k.strip().lower()] = v.strip()
    raw = next((parts[k] for k in _ADO_HOST_KEYS if parts.get(k)), "")
    name = next((parts[k] for k in _ADO_DB_KEYS if parts.get(k)), None)
    hint = (provider or "").lower()
    port: int | None = int(parts["port"]) if parts.get("port", "").isdigit() else None
    system = "sqlserver"
    if raw.startswith("(") and (h := _DESCRIPTOR_PART["HOST"].search(raw)):
        found = {k: m.group(1) for k, rx in _DESCRIPTOR_PART.items() if (m := rx.search(raw))}
        host, system = h.group(1), "oracle"
        port = int(found["PORT"]) if found.get("PORT", "").isdigit() else None
        name = found.get("SERVICE_NAME") or found.get("SID")
    elif m := re.match(r"^(?://)?([\w.-]+)(?::(\d+))?/([\w.$#-]+)$", raw):  # Oracle EZConnect host:port/service
        host, port, name, system = m.group(1), int(m.group(2)) if m.group(2) else None, m.group(3), "oracle"
    else:
        raw = re.sub(r"^(?:tcp|np|lpc):", "", raw, flags=re.I)
        host, _, rest = raw.partition(",")
        host = host.split("\\", 1)[0]  # a named instance: host\INSTANCE
        port = int(rest) if rest.strip().isdigit() else port
        if "host" in parts:
            system = "postgresql"
    for hint_word, sys_name in (
        ("oracle", "oracle"),
        ("npgsql", "postgresql"),
        ("postgres", "postgresql"),
        ("mysql", "mysql"),
    ):
        if hint_word in hint:
            system = sys_name
    if not host or host.lower() in LOOPBACK | {".", "(local)"} or host.lower().startswith("(localdb)"):
        return None
    if not _HOSTLIKE.match(host) or (system == "oracle" and not port and "." not in host and "/" not in raw):
        return None  # a TNS alias or a placeholder: no host to name
    return ConfigEndpoint(
        key=key,
        kind="database",
        system=system,
        host=host.lower(),
        port=port,
        name=name,
        evidence=evidence,
        profile=profile,
    )
