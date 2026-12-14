"""Files every estate has whatever the language: .proto services, OpenAPI documents and SQL
migrations. Their facts are declared contracts, so they're the strongest evidence a join can use."""

from __future__ import annotations

import json
import posixpath
import re

import yaml

from ..models import Entity, Evidence, GrpcService, Route, UnitFacts
from .sql import created_tables

_SERVICE = re.compile(r"^\s*service\s+(\w+)\s*\{", re.M)
_RPC = re.compile(r"^\s*rpc\s+(\w+)\s*\(", re.M)
_OPENAPI_HINT = re.compile(rb"^\s*[\"']?(openapi|swagger)[\"']?\s*:", re.M)
_HTTP_VERBS = ("get", "post", "put", "delete", "patch", "head", "options")
_PARAM = re.compile(r"\{[^}]*\}")


def proto_facts(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    matches = list(_SERVICE.finditer(source))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(source)
        methods = _RPC.findall(source[m.end() : end])
        line = source.count("\n", 0, m.start()) + 1
        facts.grpc_services.append(
            GrpcService(
                service=m.group(1), methods=methods, evidence=Evidence(path=path, line=line, quote=m.group(0).strip())
            )
        )
    return facts


def _line_of(source: str, needle: str) -> int:
    idx = source.find(needle)
    return 1 if idx < 0 else source.count("\n", 0, idx) + 1


def openapi_facts(path: str, raw: bytes) -> UnitFacts:
    facts = UnitFacts()
    if not _OPENAPI_HINT.search(raw[:4000]):
        return facts
    source = raw.decode("utf-8", "replace")
    try:
        doc = json.loads(source) if path.endswith(".json") else yaml.safe_load(source)
    except (ValueError, yaml.YAMLError):
        return facts
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        return facts
    base = ""
    servers = doc.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        url = str(servers[0].get("url", ""))
        base = "/" + url.split("://", 1)[-1].split("/", 1)[1] if "/" in url.split("://", 1)[-1] else ""
    elif isinstance(doc.get("basePath"), str):
        base = doc["basePath"]
    for route, ops in doc["paths"].items():
        if not isinstance(ops, dict):
            continue
        for verb in _HTTP_VERBS:
            if verb in ops:
                full = (base.rstrip("/") + "/" + str(route).lstrip("/")) if base else str(route)
                facts.routes.append(
                    Route(
                        method=verb.upper(),
                        path=_PARAM.sub("{param}", full),
                        framework="openapi",
                        handler=(ops[verb] or {}).get("operationId") if isinstance(ops[verb], dict) else None,
                        evidence=Evidence(path=path, line=_line_of(source, str(route)), quote=str(route)),
                    )
                )
    return facts


def sql_facts(path: str, source: str) -> UnitFacts:
    facts = UnitFacts()
    for table, line in created_tables(source):
        facts.entities.append(
            Entity(name=table, table=table, evidence=Evidence(path=path, line=line, quote=f"CREATE TABLE {table}"))
        )
    return facts


def is_contract_file(path: str) -> bool:
    name = posixpath.basename(path).lower()
    return name.endswith((".proto", ".sql")) or (
        name.endswith((".yaml", ".yml", ".json")) and any(k in name for k in ("openapi", "swagger", "api"))
    )


def contract_facts(path: str, raw: bytes) -> UnitFacts:
    lower = path.lower()
    if lower.endswith(".proto"):
        return proto_facts(path, raw.decode("utf-8", "replace"))
    if lower.endswith(".sql"):
        return sql_facts(path, raw.decode("utf-8", "replace"))
    if lower.endswith((".yaml", ".yml", ".json")):
        return openapi_facts(path, raw)
    return UnitFacts()
