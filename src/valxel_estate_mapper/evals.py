"""The eval set: labelled units, and a score for how well a prompt and model version record them.

A case is a YAML file holding a unit's code and what a correct record of it contains. Labels start
as `proposed` (an agent drafted them) and become `confirmed` when a person has checked them; only
confirmed cases gate a prompt change. Each field is scored by precision and recall:

- endpoints and outbound calls: by method and route, or by kind and target;
- decisions (business rules) and risks: by the line they point at, within 3 lines of the labelled
  one, since the same rule can be quoted from neighbouring lines;
- capabilities: by name, when at least half their words are shared.

Run it with `valxel-estate-mapper eval` (stub client) or `valxel-estate-mapper eval --live` (through the
gateway). Cases from owners' corrections are added by `valxel-estate-mapper feedback export-evals`."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import PROMPT_VERSION, SCHEMA_VERSION
from .extract import ExtractionClient, MapRequest
from .models import FileRef, Unit, UnitExtract, UnitFacts
from .parsers import facts_for
from .planner import language_of
from .validate import normalize_route, validate

LINE_WINDOW = 3
FIELDS = ("endpoints", "outbound_calls", "decisions", "risks", "capabilities")
_WORD = re.compile(r"[a-z0-9]+")
_STOP = {"a", "an", "the", "of", "for", "to", "and", "or", "in", "on", "by", "with"}


@dataclass
class Case:
    id: str
    status: str  # proposed | confirmed
    files: dict[str, str]
    expect: dict[str, list[Any]]
    lessons: list[str] = field(default_factory=list)
    source: str = ""

    def unit(self) -> Unit:
        langs = [language_of(p) or "unknown" for p in self.files]
        refs = [
            FileRef(path=p, blob_sha=hashlib.sha1(s.encode()).hexdigest(), size=len(s), language=lang)
            for (p, s), lang in zip(self.files.items(), langs, strict=True)
        ]
        return Unit(
            repo=f"eval/{self.id}", unit_id=self.id, language=langs[0], files=refs, est_tokens=0, cache_key=self.id
        )


def load_cases(root: Path, confirmed_only: bool = False) -> list[Case]:
    cases = []
    for path in sorted(root.glob("*.yaml")):
        doc = yaml.safe_load(path.read_text())
        case = Case(
            id=doc["id"],
            status=doc.get("status", "proposed"),
            files=doc["files"],
            expect=doc.get("expect", {}),
            lessons=doc.get("lessons", []),
            source=str(path),
        )
        if not confirmed_only or case.status == "confirmed":
            cases.append(case)
    return cases


def _words(s: str) -> set[str]:
    return {w.rstrip("s") for w in _WORD.findall(s.lower()) if w not in _STOP}


def _endpoint_key(s: str) -> str:
    method, _, path = s.strip().partition(" ")
    return f"{method.upper()} {normalize_route(path)}"


def _call_key(kind: str, target: str) -> str:
    target = target.strip().lower()
    if kind == "http" and target.startswith("/"):
        target = normalize_route(target)
    return f"{kind} {target}"


def _line_of(code: dict[str, str], path: str, quote: str) -> int | None:
    for i, line in enumerate(code.get(path, "").splitlines(), 1):
        if quote in line:
            return i
    return None


@dataclass
class FieldScore:
    """Precision counts predicted items (tp, fp); recall counts labels (hit, fn). They differ when
    two claims quote the same rule."""

    tp: int = 0
    fp: int = 0
    hit: int = 0
    fn: int = 0
    missed: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)

    def add(self, o: FieldScore) -> None:
        self.tp, self.fp, self.hit, self.fn = self.tp + o.tp, self.fp + o.fp, self.hit + o.hit, self.fn + o.fn


def _set_score(predicted: Iterable[str], expected: Iterable[str]) -> FieldScore:
    p, e = set(predicted), set(expected)
    both = len(p & e)
    return FieldScore(tp=both, fp=len(p - e), hit=both, fn=len(e - p), missed=sorted(e - p), extra=sorted(p - e))


def _line_score(claims: list[Any], labels: list[dict[str, str]], code: dict[str, str]) -> FieldScore:
    wanted = []
    for label in labels:
        line = _line_of(code, label["file"], label["quote"])
        if line is None:
            raise ValueError(f"label quote {label['quote']!r} is not in {label['file']}")
        wanted.append((label["file"], line, label["quote"]))
    hit_labels: set[int] = set()
    score = FieldScore()
    for c in claims:
        matched = [
            i
            for i, (path, line, _) in enumerate(wanted)
            if any(ev.path == path and abs(ev.line - line) <= LINE_WINDOW for ev in c.evidence)
        ]
        if matched:
            score.tp += 1
            hit_labels.update(matched)
        else:
            score.fp += 1
            score.extra.append(c.text[:80])
    score.hit, score.fn = len(hit_labels), len(wanted) - len(hit_labels)
    score.missed = [q for i, (_, _, q) in enumerate(wanted) if i not in hit_labels]
    return score


def _name_score(names: list[str], labels: list[str]) -> FieldScore:
    hit: set[int] = set()
    score = FieldScore()
    for n in names:
        w = _words(n)
        matched = [i for i, label in enumerate(labels) if w and len(w & _words(label)) * 2 >= len(_words(label))]
        if matched:
            score.tp += 1
            hit.update(matched)
        else:
            score.fp += 1
            score.extra.append(n)
    score.hit, score.fn = len(hit), len(labels) - len(hit)
    score.missed = [label for i, label in enumerate(labels) if i not in hit]
    return score


def _near(claims: list[Any], focus: list[dict[str, str]], code: dict[str, str]) -> list[Any]:
    lines = [(f["file"], _line_of(code, f["file"], f["quote"])) for f in focus]
    return [
        c
        for c in claims
        if any(
            ev.path == p and n is not None and abs(ev.line - n) <= LINE_WINDOW for ev in c.evidence for p, n in lines
        )
    ]


def score_extract(case: Case, extract: UnitExtract | None) -> dict[str, FieldScore]:
    x = extract or UnitExtract()
    e = case.expect
    if e.get("focus"):  # a case from one correction: only claims near the corrected line count
        x = x.model_copy(
            update={
                "decisions": _near(x.decisions, e["focus"], case.files),
                "risks": _near(x.risks, e["focus"], case.files),
                "endpoints": [],
                "outbound_calls": [],
                "capabilities": [],
            }
        )
    return {
        "endpoints": _set_score(
            (_endpoint_key(f"{ep.method} {ep.path}") for ep in x.endpoints),
            (_endpoint_key(s) for s in e.get("endpoints", [])),
        ),
        "outbound_calls": _set_score(
            (_call_key(c.kind, c.target) for c in x.outbound_calls),
            (_call_key(*s.split(" ", 1)) for s in e.get("outbound_calls", [])),
        ),
        "decisions": _line_score(x.decisions, e.get("decisions", []), case.files),
        "risks": _line_score(x.risks, e.get("risks", []), case.files),
        "capabilities": _name_score([c.name for c in x.capabilities], e.get("capabilities", [])),
    }


def run(client: ExtractionClient, cases: list[Case], retries: int = 1) -> dict[str, Any]:
    """Map every case as a job would (same request, same validation, same retries) and score it."""
    totals = {f: FieldScore() for f in FIELDS}
    out_cases = []
    valid = tokens_in = tokens_out = 0
    for case in cases:
        facts = UnitFacts()
        for path, source in case.files.items():
            facts.extend(facts_for(path, language_of(path) or "unknown", source.encode()))
        req = MapRequest(unit=case.unit(), code=case.files, facts=facts, lessons=case.lessons)
        extract, errors = None, []
        for _ in range(retries + 1):
            req.errors = errors
            resp = client.extract(req)
            tokens_in += resp.input_tokens
            tokens_out += resp.output_tokens
            if resp.error:
                errors = [resp.error]
                continue
            extract, errors = validate(resp.data, case.files, facts)
            if extract is not None:
                break
        valid += extract is not None
        scores = score_extract(case, extract)
        for f, s in scores.items():
            totals[f].add(s)
        out_cases.append(
            {
                "id": case.id,
                "status": case.status,
                "valid": extract is not None,
                "errors": errors[:5],
                "missed": {f: s.missed for f, s in scores.items() if s.missed},
                "extra": {f: s.extra for f, s in scores.items() if s.extra},
            }
        )
    fields = {}
    for f in FIELDS:
        t = totals[f]
        fields[f] = {
            "precision": round(t.tp / (t.tp + t.fp), 3) if t.tp + t.fp else None,
            "recall": round(t.hit / (t.hit + t.fn), 3) if t.hit + t.fn else None,
            "labels": t.hit + t.fn,
        }
    return {
        "model": client.model,
        "prompt_version": PROMPT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "cases": len(cases),
        "confirmed": sum(c.status == "confirmed" for c in cases),
        "valid": valid,
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "fields": fields,
        "per_case": out_cases,
    }


def below(report: dict[str, Any], min_recall: float, min_precision: float) -> list[str]:
    """The fields that fall short of the gate, for a non-zero exit."""
    short = []
    for f, s in report["fields"].items():
        if s["recall"] is not None and s["recall"] < min_recall:
            short.append(f"{f} recall {s['recall']} < {min_recall}")
        if s["precision"] is not None and s["precision"] < min_precision:
            short.append(f"{f} precision {s['precision']} < {min_precision}")
    return short
