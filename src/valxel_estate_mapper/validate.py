"""C3: validate. An extract is accepted only when it can be checked against the code:
- it matches the schema;
- every evidence points at a file in the unit and a line that exists;
- every quote appears in that file within a few lines of where it says;
- it lists the routes the parser found, and every route it adds appears in the code.
Failures go back to the model with the errors; after the allowed retries the unit is stored as
`needs_review` and shown first at the adoption gate."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import ValidationError

from .models import Evidence, UnitExtract, UnitFacts

QUOTE_WINDOW = 3
_PARAM = re.compile(r"\{[^}]*\}|:[A-Za-z_]\w*|<[^>]*>")
_WS = re.compile(r"\s+")


def normalize_route(path: str) -> str:
    """Route templates compared across frameworks: /a/:id, /a/{id} and /a/<int:id> are the same."""
    path = _PARAM.sub("{param}", path.split("?", 1)[0])
    if len(path) > 1:
        path = path.rstrip("/")
    return path or "/"


def _squash(s: str) -> str:
    return _WS.sub(" ", s).strip()


def _evidence_items(extract: UnitExtract) -> Iterable[tuple[str, Evidence]]:
    for i, c in enumerate(extract.responsibilities):
        for e in c.evidence:
            yield f"responsibilities[{i}]", e
    for i, c in enumerate(extract.decisions):
        for e in c.evidence:
            yield f"decisions[{i}]", e
    for i, c in enumerate(extract.risks):
        for e in c.evidence:
            yield f"risks[{i}]", e
    for i, ep in enumerate(extract.endpoints):
        yield f"endpoints[{i}]", ep.evidence
    for i, call in enumerate(extract.outbound_calls):
        yield f"outbound_calls[{i}]", call.evidence
    for i, cap in enumerate(extract.capabilities):
        for e in cap.evidence:
            yield f"capabilities[{i}]", e


def check_evidence(where: str, ev: Evidence, code: Mapping[str, list[str]]) -> str | None:
    lines = code.get(ev.path)
    if lines is None:
        return f"{where}: {ev.path} is not a file in this unit"
    if ev.line > len(lines):
        return f"{where}: {ev.path} has {len(lines)} lines, not {ev.line}"
    if ev.quote:
        want = _squash(ev.quote)
        lo, hi = max(0, ev.line - 1 - QUOTE_WINDOW), min(len(lines), ev.line + QUOTE_WINDOW)
        window = _squash(" ".join(lines[lo:hi]))
        if want and want not in window:
            return f"{where}: the quote {ev.quote[:60]!r} is not at {ev.path}:{ev.line}"
    return None


def validate(
    data: dict[str, Any] | None, code: Mapping[str, str], facts: UnitFacts
) -> tuple[UnitExtract | None, list[str]]:
    if data is None:
        return None, ["no record was returned"]
    try:
        extract = UnitExtract.model_validate(data)
    except ValidationError as exc:
        return None, [f"schema: {e['loc']}: {e['msg']}" for e in exc.errors()[:10]]

    lines = {path: source.splitlines() for path, source in code.items()}
    errors = [err for where, ev in _evidence_items(extract) if (err := check_evidence(where, ev, lines))]

    found = {(r.method, normalize_route(r.path)) for r in facts.routes}
    listed = {(e.method.upper(), normalize_route(e.path)) for e in extract.endpoints}
    listed_paths = {p for _, p in listed}
    missing = sorted(f"{m} {p}" for m, p in found if (m, p) not in listed and not (m == "ANY" and p in listed_paths))
    if missing:
        errors.append("endpoints missing that the code serves: " + ", ".join(missing[:20]))

    all_code = "\n".join(code.values())
    for i, ep in enumerate(extract.endpoints):
        if ep.method.upper() == "RPC":
            continue
        # Frameworks compose routes from parts (a class prefix and a method path), so each literal
        # segment must appear in the code, not the whole path.
        segments = [s for s in normalize_route(ep.path).split("/") if s and s != "{param}"]
        absent = [s for s in segments if s not in all_code]
        if absent:
            errors.append(f"endpoints[{i}]: {ep.path} does not appear in the code (no {absent[0]!r})")
    return (extract if not errors else None), errors[:25]
