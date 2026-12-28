"""Where Estate Mapper keeps jobs, extracts, repo snapshots and the estate graph.

There is one graph per estate, not one per job: each repo keeps its latest snapshot, and the estate
graph is rebuilt from all of them whenever a repo is mapped, forgotten or runtime facts arrive.

`InMemoryStore` serves tests and one-off runs; `FileStore` keeps the same records as JSON files in a
directory, so a local re-run reuses every extract whose code hasn't changed. `PostgresStore`
(store_pg.py) keeps them in a database, so any Estate Mapper pod serves any workspace: the service's store.
`lock(name)` serializes a repo's snapshot and the estate graph: within a process here, across pods there.
Extracts are derived from the customer's code, so every store lives inside the customer's own
installation; Valxel holds none of it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Protocol

from .models import ExtractRecord, ExtractStatus, Job, JobStage, RepoInventory, RepoSnapshot, RuntimeFact, SystemGraph


class FinishedAttempt(Exception):
    """Another writer already committed this attempt's terminal state."""


class Store(Protocol):
    def save_job(self, job: Job) -> None: ...
    def get_job(self, job_id: str) -> Job | None: ...
    def list_jobs(self) -> list[Job]: ...
    def get_extract(self, cache_key: str) -> ExtractRecord | None: ...
    def put_extract(self, record: ExtractRecord) -> None: ...
    def extracts_for(self, job_id: str) -> list[ExtractRecord]: ...
    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None: ...
    def save_inventory(self, job_id: str, inv: RepoInventory) -> None: ...
    def inventories(self, job_id: str) -> list[RepoInventory]: ...
    def put_snapshot(self, snap: RepoSnapshot) -> None: ...
    def get_snapshot(self, repo: str) -> RepoSnapshot | None: ...
    def snapshots(self) -> list[RepoSnapshot]: ...
    def delete_snapshot(self, repo: str) -> bool: ...
    def add_runtime(self, facts: list[RuntimeFact]) -> None: ...
    def runtime(self) -> list[RuntimeFact]: ...
    def save_estate(self, graph: SystemGraph) -> None: ...
    def get_estate(self) -> SystemGraph | None: ...
    def lock(self, name: str) -> AbstractContextManager[None]: ...


def _runtime_key(f: RuntimeFact) -> str:
    return f"{f.source}|{f.target}|{f.kind.value}|{f.detail}"


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.extracts: dict[str, ExtractRecord] = {}
        self.job_extracts: dict[str, list[str]] = {}
        self.invs: dict[str, list[RepoInventory]] = {}
        self.snaps: dict[str, RepoSnapshot] = {}
        self.runtime_facts: dict[str, RuntimeFact] = {}
        self.estate: SystemGraph | None = None
        self._named: dict[str, threading.Lock] = {}

    @contextmanager
    def lock(self, name: str) -> Iterator[None]:
        with self._lock:
            held = self._named.setdefault(name, threading.Lock())
        with held:
            yield

    def save_job(self, job: Job) -> None:
        with self._lock:
            previous = self.jobs.get(job.job_id)
            if previous and previous.stage in (JobStage.FAILED, JobStage.DONE):
                raise FinishedAttempt(job.job_id)
            self.jobs[job.job_id] = job.model_copy(deep=True)

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            job = self.jobs.get(job_id)
            return job.model_copy(deep=True) if job else None

    def list_jobs(self) -> list[Job]:
        with self._lock:
            return sorted(
                (j.model_copy(deep=True) for j in self.jobs.values()), key=lambda j: j.created_at, reverse=True
            )

    def get_extract(self, cache_key: str) -> ExtractRecord | None:
        with self._lock:
            rec = self.extracts.get(cache_key)
            if rec is None or rec.status == ExtractStatus.SUPERSEDED:
                return None
            return rec

    def put_extract(self, record: ExtractRecord) -> None:
        with self._lock:
            for key, old in self.extracts.items():
                if old.repo == record.repo and old.unit_id == record.unit_id and key != record.cache_key:
                    old.status = ExtractStatus.SUPERSEDED
            self.extracts[record.cache_key] = record

    def extracts_for(self, job_id: str) -> list[ExtractRecord]:
        with self._lock:
            return [self.extracts[k] for k in self.job_extracts.get(job_id, []) if k in self.extracts]

    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None:
        with self._lock:
            self.job_extracts[job_id] = list(dict.fromkeys(self.job_extracts.get(job_id, []) + cache_keys))

    def save_inventory(self, job_id: str, inv: RepoInventory) -> None:
        with self._lock:
            self.invs.setdefault(job_id, [])
            self.invs[job_id] = [i for i in self.invs[job_id] if i.repo != inv.repo] + [inv]

    def inventories(self, job_id: str) -> list[RepoInventory]:
        with self._lock:
            return list(self.invs.get(job_id, []))

    def put_snapshot(self, snap: RepoSnapshot) -> None:
        with self._lock:
            self.snaps[snap.repo] = snap

    def get_snapshot(self, repo: str) -> RepoSnapshot | None:
        with self._lock:
            return self.snaps.get(repo)

    def snapshots(self) -> list[RepoSnapshot]:
        with self._lock:
            return [self.snaps[k] for k in sorted(self.snaps)]

    def delete_snapshot(self, repo: str) -> bool:
        with self._lock:
            return self.snaps.pop(repo, None) is not None

    def add_runtime(self, facts: list[RuntimeFact]) -> None:
        """Newer facts about the same edge replace older ones."""
        with self._lock:
            for f in facts:
                self.runtime_facts[_runtime_key(f)] = f

    def runtime(self) -> list[RuntimeFact]:
        with self._lock:
            return list(self.runtime_facts.values())

    def save_estate(self, graph: SystemGraph) -> None:
        with self._lock:
            self.estate = graph

    def get_estate(self) -> SystemGraph | None:
        from .evidence import current

        with self._lock:
            return current(self.estate)


class FileStore(InMemoryStore):
    """The in-memory store, written through to JSON files under one directory."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self._load()

    def _path(self, name: str) -> Path:
        return self.root / f"{name}.json"

    def _load(self) -> None:
        def read(name: str) -> object:
            p = self._path(name)
            return json.loads(p.read_text()) if p.exists() else None

        for j in read("jobs") or []:
            job = Job.model_validate(j)
            self.jobs[job.job_id] = job
        for r in read("extracts") or []:
            rec = ExtractRecord.model_validate(r)
            self.extracts[rec.cache_key] = rec
        self.job_extracts = read("job_extracts") or {}
        for job_id, invs in (read("inventories") or {}).items():
            self.invs[job_id] = [RepoInventory.model_validate(i) for i in invs]
        for s in read("snapshots") or []:
            snap = RepoSnapshot.model_validate(s)
            self.snaps[snap.repo] = snap
        for f in read("runtime") or []:
            fact = RuntimeFact.model_validate(f)
            self.runtime_facts[_runtime_key(fact)] = fact
        if (g := read("estate")) is not None:
            self.estate = SystemGraph.model_validate(g)

    def _flush(self, *names: str) -> None:
        """Write only the files whose records changed."""
        data = {
            "jobs": lambda: [j.model_dump(mode="json") for j in self.jobs.values()],
            "extracts": lambda: [r.model_dump(mode="json") for r in self.extracts.values()],
            "job_extracts": lambda: self.job_extracts,
            "inventories": lambda: {k: [i.model_dump(mode="json") for i in v] for k, v in self.invs.items()},
            "snapshots": lambda: [s.model_dump(mode="json") for s in self.snaps.values()],
            "runtime": lambda: [f.model_dump(mode="json") for f in self.runtime_facts.values()],
            "estate": lambda: self.estate.stored() if self.estate else None,
        }
        for name in names:
            tmp = self._path(name).with_suffix(".tmp")
            tmp.write_text(json.dumps(data[name](), default=str))
            tmp.replace(self._path(name))

    def save_job(self, job: Job) -> None:
        with self._lock:
            super().save_job(job)
            self._flush("jobs")

    def put_extract(self, record: ExtractRecord) -> None:
        with self._lock:
            super().put_extract(record)
            self._flush("extracts")

    def link_extracts(self, job_id: str, cache_keys: list[str]) -> None:
        with self._lock:
            super().link_extracts(job_id, cache_keys)
            self._flush("job_extracts")

    def save_inventory(self, job_id: str, inv: RepoInventory) -> None:
        with self._lock:
            super().save_inventory(job_id, inv)
            self._flush("inventories")

    def put_snapshot(self, snap: RepoSnapshot) -> None:
        with self._lock:
            super().put_snapshot(snap)
            self._flush("snapshots")

    def delete_snapshot(self, repo: str) -> bool:
        with self._lock:
            removed = super().delete_snapshot(repo)
            self._flush("snapshots")
            return removed

    def add_runtime(self, facts: list[RuntimeFact]) -> None:
        with self._lock:
            super().add_runtime(facts)
            self._flush("runtime")

    def save_estate(self, graph: SystemGraph) -> None:
        with self._lock:
            super().save_estate(graph)
            self._flush("estate")
