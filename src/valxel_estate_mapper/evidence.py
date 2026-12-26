"""Workspace-local runtime evidence. The graph and its watermarks form one durable record."""

import os
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field

from .models import JobStage, Observation, RuntimeStatus, SourceState, SystemGraph, utcnow
from .reduce import join, resolve_runtime


class Refresh(BaseModel):
    version: Literal[2]
    domain: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
    sources: list[Observation] = Field(min_length=1, max_length=3)


class InvalidRefresh(ValueError):
    pass


def merge(previous: dict[str, SourceState], refresh: Refresh, now: datetime) -> dict[str, SourceState]:
    state = previous.copy()
    if (
        len({b.source for b in refresh.sources}) != len(refresh.sources)
        or sum(len(b.facts) for b in refresh.sources) > 10000
    ):
        raise InvalidRefresh("duplicate sources or excessive facts")
    for b in refresh.sources:
        key = f"{refresh.domain}/{b.source}"
        old = state.get(key)
        if b.observed_at > b.fetched_at or b.fetched_at > now + timedelta(minutes=2):
            raise InvalidRefresh("invalid observation clock")
        if any(f.window != b.window for f in b.facts):
            raise InvalidRefresh("inconsistent window")
        if old:
            if b.observed_at < old.observed_at:
                raise InvalidRefresh("older observation")
            if b.observed_at == old.observed_at and (old.complete or not b.complete):
                if b.complete != old.complete or (b.complete and b.facts != old.facts):
                    raise InvalidRefresh("conflicting observation")
                continue
        # Keep historical evidence for diagnosis during partial reads. Never re-date it as current.
        value = SourceState(**b.model_dump(), pushed_at=now)
        if b.complete:
            value.last_complete = b.observed_at
            value.last_complete_push = now
        elif old:
            value.facts = old.facts
            value.last_complete = old.last_complete
            value.last_complete_push = old.last_complete_push
        state[key] = value
    return state


def status(state, now):
    age = timedelta(seconds=int(os.getenv("VALXEL_RUNTIME_MAX_AGE_S", "108000")))
    return {
        k: dict(
            state="partial" if not b.complete else "stale" if now >= b.observed_at + age else "fresh",
            observed_at=b.observed_at,
            fetched_at=b.fetched_at,
            pushed_at=b.pushed_at,
            last_complete=b.last_complete,
            last_complete_push=b.last_complete_push,
            expires_at=b.observed_at + age,
            window=b.window,
            facts=len(b.facts),
        )
        for k, b in state.items()
    }


def build(summaries, sources, now):
    health = status(sources, now)
    # Precedence is per resolved pair and protocol, never a sum of overlapping sources.
    best = {}
    for key, b in sources.items():
        if health[key]["state"] != "fresh":
            continue
        for fact in resolve_runtime(summaries, b.facts):
            pair = (fact.source, fact.target, fact.kind)
            rank = (b.source == "service_graph", b.observed_at)
            if pair not in best or rank > best[pair][0]:
                rate = fact.calls_per_min if (b.source == "service_graph" or fact.rate_basis == "uniform") else None
                best[pair] = (rank, fact.model_copy(update={"calls_per_min": rate}))
            elif rank == best[pair][0]:
                # Multiple operations do not establish a reliable component total.
                best[pair][1].calls_per_min = None
    graph = join(summaries, [row for _, row in best.values()])
    graph.observations = sources
    # An observation for another service of the same protocol is not negative evidence here.
    for edge in graph.edges:
        if edge.runtime == RuntimeStatus.CODE_ONLY:
            edge.runtime = RuntimeStatus.UNKNOWN
    return graph


def current(graph: SystemGraph | None) -> SystemGraph | None:
    if graph is None or not graph.observations:
        return graph
    now = utcnow()
    if all(v["state"] == "fresh" for v in status(graph.observations, now).values()):
        return graph
    # Re-evaluate expiry even if no more pushes arrive. Keep the revisions of the original join.
    result = build(graph.components, graph.observations, now)
    result.component_commits = graph.component_commits
    result.built_at = graph.built_at
    return result


def health_report(store):
    now = utcnow()
    graph = store.get_estate()
    jobs = []
    for job in store.list_jobs():
        c = job.counts
        jobs.append(
            dict(
                job_id=job.job_id,
                updated_at=job.updated_at.isoformat(),
                input_tokens=c.input_tokens,
                output_tokens=c.output_tokens,
                stage=job.stage.value,
                active=job.stage not in (JobStage.DONE, JobStage.FAILED),
                stage_seconds=max(
                    0,
                    (
                        (job.updated_at if job.stage in (JobStage.DONE, JobStage.FAILED) else now)
                        - job.stage_started_at
                    ).total_seconds(),
                ),
                silent_seconds=max(0, (now - job.updated_at).total_seconds()),
                interrupted=(job.error or "").startswith("interrupted:"),
                units=c.units,
                validated=c.valid + c.cached,
                needs_review=c.needs_review,
                review_fraction=c.needs_review / c.units if c.units else None,
                tokens=c.input_tokens + c.output_tokens,
                tokens_per_validated=(c.input_tokens + c.output_tokens) / c.valid if c.valid else None,
            )
        )
    return {"sources": status(graph.observations, now) if graph else {}, "jobs": jobs}


def unavailable(graph, touched):
    """Only block affected components. Preserve explicit, code-only access to the graph."""
    if not graph.observations:
        return (
            ["legacy evidence has no observation clock"]
            if any(
                (edge.source in touched or edge.target in touched) and edge.runtime != RuntimeStatus.UNKNOWN
                for edge in graph.edges
            )
            else []
        )
    states = status(graph.observations, utcnow())
    return [
        key
        for key, b in graph.observations.items()
        if states[key]["state"] != "fresh"
        and any(f.source in touched or f.target in touched for f in resolve_runtime(graph.components, b.facts))
    ]
