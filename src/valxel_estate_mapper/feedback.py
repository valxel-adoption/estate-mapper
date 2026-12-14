"""Owners' corrections, and what later runs learn from them.

When an architect or owner rejects or edits a mapped claim, the correction is kept as a record
in the domain's governance repo (`feedback/<domain>.yaml`): the claim, its evidence, a verdict, what
is true instead and why, and how widely it applies. The owner's edit to the catalog wins for that
claim at once. Beyond it, a record spreads only once it is approved (`approved: true`):

- **Lessons.** Approved corrections become short lines in the map prompt for every unit in their
  scope (a repo or component, a domain, or the estate), as facts about the code, never as
  instructions. Units in scope are mapped again on the next run, because the lessons are part of
  their cache key. At most `MAX_LESSONS` per repo, newest first.
- **Eval cases.** `export_evals` turns each correction with a quote into a confirmed eval case, so
  no later prompt or model brings the mistake back.
- **Validator rules and prompt changes** stay manual: a mechanical mistake becomes a check in
  validate.py, and a verdict that recurs across domains becomes a prompt change, gated by the evals.

The model is not retrained and remembers nothing between calls; the lessons are what changes."""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field

MAX_LESSONS = 30


class FeedbackRecord(BaseModel):
    id: str
    domain: str
    repo: str
    component: str | None = None
    unit: str | None = None
    claim: str  # what the record said
    file: str | None = None  # its evidence
    line: int | None = None
    quote: str | None = None
    verdict: Literal["wrong_reading", "missing", "too_vague", "wrong_term", "correct"]
    correction: str = ""  # what is true instead, in the owner's words
    reason: str = ""
    scope: Literal["unit", "component", "repo", "domain", "estate"] = "domain"
    reviewer: str = ""
    commit: str | None = None  # the commit the claim was mapped from
    approved: bool = False  # approved to spread beyond its own claim
    created: str = Field(default_factory=lambda: datetime.now(UTC).date().isoformat())


def load(governance: Path) -> list[FeedbackRecord]:
    """Every record under `feedback/` in a governance repo checkout (one file per domain)."""
    out = []
    for f in sorted((governance / "feedback").glob("*.yaml")):
        for raw in yaml.safe_load(f.read_text()) or []:
            out.append(FeedbackRecord.model_validate(raw))
    return out


def lessons_for(records: list[FeedbackRecord], repo: str, domain: str) -> list[str]:
    """The lines a repo's map prompt carries: approved corrections whose scope covers it."""
    picked = []
    for r in sorted(records, key=lambda r: r.created, reverse=True):
        if not r.approved or r.verdict == "correct" or not r.correction:
            continue
        covers = (
            r.scope == "estate"
            or (r.scope == "domain" and r.domain == domain)
            or (r.scope in ("repo", "component", "unit") and r.repo == repo)
        )
        if covers:
            if r.scope in ("component", "unit", "repo"):
                where = r.component or r.repo
            else:
                where = r.domain if r.scope == "domain" else ""
            text = f"{r.correction} ({r.reason})" if r.reason else r.correction
            picked.append(f"In {where}: {text}" if where else text)
    return picked[:MAX_LESSONS]


def _read_at(source: Path, commit: str, path: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(source), "show", f"{commit}:{path}"], capture_output=True, check=True, timeout=30
        ).stdout.decode("utf-8", "replace")
    except (subprocess.SubprocessError, OSError):
        return None


def export_evals(records: list[FeedbackRecord], sources: dict[str, Path], out: Path) -> list[Path]:
    """One confirmed eval case per correction that can be scored: a rule the record missed (now a
    label) or one it read wrongly (its line stays unlabelled, so claiming it again counts against
    precision). The file is read from the repo at the commit the claim was mapped from.
    `sources`: repo name -> local checkout."""
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for r in records:
        if r.verdict not in ("missing", "wrong_reading") or not (r.file and r.quote and r.commit):
            continue
        source = sources.get(r.repo)
        code = _read_at(source, r.commit, r.file) if source else None
        if code is None or r.quote not in code:
            continue
        line = {"file": r.file, "quote": r.quote}
        # Only claims near the corrected line are scored, so the file's other rules don't count.
        expect: dict[str, list] = {"decisions": [line] if r.verdict == "missing" else [], "focus": [line]}
        case = {
            "id": f"feedback-{r.id}",
            "status": "confirmed",  # an owner made the correction
            "source": f"{r.repo}@{r.commit} ({r.verdict}: {r.reason or r.correction})",
            "files": {r.file: code},
            "expect": expect,
        }
        path = out / f"feedback-{r.id}.yaml"
        path.write_text(yaml.safe_dump(case, sort_keys=False, allow_unicode=True))
        written.append(path)
    return written
