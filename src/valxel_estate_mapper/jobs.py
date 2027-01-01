"""A Estate Mapper job: Discover, plan, map with validation and retries, reduce, then rejoin the estate.

The repos in a job run in parallel, each through its own stages, which the job records so the tool
(or a person) can follow it through the jobs API. Every model call, from every repo and every job
on this runner, takes a slot from one shared cap, so the LLM gateway sees a steady load however the
estate is batched. Units whose cache key already has a valid extract are skipped, so a re-run after
a merge only pays for the code that changed. Batch submission replaces the live calls once the LLM
gateway offers a batch API, with the same requests and validation.

A job does not build a graph of its own. Each repo it maps replaces that repo's snapshot, and
the estate graph is rebuilt from every repo's latest snapshot. Calls into a repo that a later batch
maps stay unresolved until that batch finishes, and then resolve without any new model calls."""

from __future__ import annotations

import fnmatch
import hashlib
import logging
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import evidence, review, telemetry
from .extract import ExtractionClient, MapRequest, MapResponse
from .gitutil import blobs, clone, ls_tree, resolve_commit, tree_shas
from .inventory import inventory
from .models import (
    DeclaredContracts,
    ExtractRecord,
    ExtractStatus,
    Job,
    JobStage,
    RepoInventory,
    RepoScope,
    RepoSnapshot,
    RuntimeFact,
    SystemGraph,
    Unit,
    UnitExtract,
    UnitFacts,
    utcnow,
)
from .parsers import config_facts, contract_facts, facts_for, is_config_file, is_contract_file, wsdl_services
from .planner import (
    DEFAULT_TOKEN_BUDGET,
    SOURCE_EXTENSIONS,
    coverage,
    is_skipped,
    is_test_path,
    language_of,
    plan_units,
)
from .reduce import attach_repo_facts, component_for, component_for_path, join, resolve_runtime, summarize
from .review import Reviewer
from .store import FinishedAttempt, Store
from .validate import normalize_route, validate

log = logging.getLogger(__name__)

DEFAULT_RETRIES = 2
DEFAULT_BATCH_MIN = 20
DEFAULT_REPO_WORKERS = 3
DEFAULT_MAX_IN_FLIGHT = 16


def token_for(url: str, credentials: dict[str, str]) -> str | None:
    """The job's token for a repo URL: keyed "<host>/<org>" ("github.com/acme-orders")."""
    rest = url.removeprefix("https://").split("/")
    return credentials.get(f"{rest[0]}/{rest[1]}") if len(rest) > 2 else None


def new_job(scope: list[RepoScope], data_class: str = "general") -> Job:
    return Job(job_id=uuid.uuid4().hex[:12], scope=scope, data_class=data_class)


def fail_interrupted(store) -> int:
    """Jobs a previous process left mid-run: nothing will finish them, so say so. Call when a store is
    opened, before this process starts any job. Their finished extracts stay cached, so the next
    job over the same repos only pays for what's left. A shared store (Postgres) fails only the jobs
    whose pod stopped renewing their lease: other pods' jobs are still running."""
    if hasattr(store, "sweep"):
        return store.sweep()
    n = 0
    for job in store.list_jobs():
        if job.stage not in (JobStage.DONE, JobStage.FAILED):
            job.stage, job.error, job.updated_at = (
                JobStage.FAILED,
                "interrupted: Estate Mapper restarted mid-job",
                utcnow(),
            )
            try:
                store.save_job(job)
            except FinishedAttempt:
                continue
            telemetry.terminal("interrupted", (job.updated_at - job.created_at).total_seconds())
            n += 1
    return n


def repo_name(scope: RepoScope) -> str:
    """The repo's name in the estate. For a clone URL it keeps the owner ("acme-payments/api"), since
    an estate with one organization per domain has many repos called api; for a local path it is the
    directory name."""
    repo = scope.repo.rstrip("/").removesuffix(".git")
    if repo.startswith("https://"):
        parts = [p for p in urlsplit(repo).path.split("/") if p]
        return "/".join(parts[-2:]) if parts else repo
    return repo.rsplit("/", 1)[-1]


def repo_source(scope: RepoScope) -> str:
    repo = scope.repo.rstrip("/").removesuffix(".git")
    return repo if repo.startswith("https://") else str(Path(repo).expanduser().resolve())


class Runner:
    def __init__(
        self,
        store: Store,
        client: ExtractionClient,
        *,
        retries: int = DEFAULT_RETRIES,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        workers: int | None = None,  # units mapped at once in one repo; default: the shared cap
        repo_workers: int = DEFAULT_REPO_WORKERS,
        max_in_flight: int = DEFAULT_MAX_IN_FLIGHT,
        workdir: Path | None = None,
        batch: bool = False,
        batch_min: int = DEFAULT_BATCH_MIN,
        reviewer: Reviewer | None = None,
        audit_rate: float = 0.0,
        lessons: Callable[[str], list[str]] | None = None,
    ):
        """`batch`: map a repo's uncached units as Message Batches, in rounds (a round with fewer
        than `batch_min` units, and the last retry round, go live). `reviewer`: check high-stakes
        claims and audit `audit_rate` of accepted units. `lessons`: owners' approved corrections
        for a repo, carried in its map prompt."""
        self._check: Callable[[], None] = lambda: None
        self.store = store
        self.client = client
        self.retries = retries
        self.token_budget = token_budget
        self.workers = workers or max(1, max_in_flight)
        self.repo_workers = repo_workers
        self.workdir = workdir
        self.batch = batch
        self.batch_min = batch_min
        self.reviewer = reviewer
        self.audit_rate = audit_rate
        self.lessons = lessons
        self._calls = threading.BoundedSemaphore(max(1, max_in_flight))

    def guarded(self, check: Callable[[], None]) -> Runner:
        """Bind the live approval to this job alone. Keep the shared model-call semaphore."""
        runner = copy(self)
        runner._check = check
        return runner

    def _update(self, job: Job, lock: threading.Lock, stage: JobStage | None = None, repo: str | None = None) -> None:
        with lock:
            if repo is not None and stage is not None:
                job.repos[repo] = stage
            elif stage is not None and stage != job.stage:
                job.stage_started_at = utcnow()
                job.stage = stage
            job.updated_at = utcnow()
            self.store.save_job(job)

    def run(
        self,
        job: Job,
        runtime: Iterable[RuntimeFact] = (),
        credentials: dict[str, str] | None = None,
        parent: object = None,
    ) -> Job:
        """Map every repo in the job's scope. `credentials` ("github.com/<org>" -> a read-only token
        minted for this job) are used to clone and are never stored. `parent`: the caller's trace
        context (telemetry.extract), so this job's spans join the caller's trace."""
        started = time.monotonic()
        with telemetry.span(
            "estate_mapper.job", parent, job_id=job.job_id, data_class=job.data_class, repos=len(job.scope)
        ) as s:
            log.info("mapping job %s started: %d repos", job.job_id, len(job.scope))
            outcome = "failed"
            won = False
            try:
                self._check()
                self._run(job, runtime, credentials)
                won = True
                outcome = "failed" if job.stage == JobStage.FAILED else "done"
            except FinishedAttempt:
                # A lease sweep or an earlier worker already accounted for this attempt.
                return self.store.get_job(job.job_id) or job
            except Exception as exc:
                job.stage, job.updated_at, job.error = JobStage.FAILED, utcnow(), type(exc).__name__
                try:
                    self.store.save_job(job)
                    won = True
                except FinishedAttempt:
                    pass
                except Exception:
                    # No confirmed commit. Leave reconciliation to the durable store's lease sweep.
                    if hasattr(self.store, "abandon"):
                        self.store.abandon(job.job_id)
                    log.exception("could not persist failed job")
                raise
            finally:
                if won:
                    telemetry.terminal(
                        outcome,
                        time.monotonic() - started,
                        s,
                        units=job.counts.units,
                        cached=job.counts.cached,
                        mapped=job.counts.mapped,
                        needs_review=job.counts.needs_review,
                        model_calls=job.counts.model_calls,
                        input_tokens=job.counts.input_tokens,
                        output_tokens=job.counts.output_tokens,
                    )
        log.info(
            "mapping job %s %s: %d units, %d cached, %d mapped, %d need review",
            job.job_id,
            outcome,
            job.counts.units,
            job.counts.cached,
            job.counts.mapped,
            job.counts.needs_review,
        )
        return job

    def _run(self, job: Job, runtime: Iterable[RuntimeFact], credentials: dict[str, str] | None) -> None:
        lock = threading.Lock()
        job.repos = {repo_name(s): JobStage.QUEUED for s in job.scope}
        self._update(job, lock, JobStage.DISCOVER)
        failures: dict[str, str] = {}
        parallel = max(1, min(self.repo_workers, len(job.scope)))
        with tempfile.TemporaryDirectory(dir=self.workdir) as tmp, ThreadPoolExecutor(max_workers=parallel) as pool:
            running = {
                pool.submit(telemetry.bind(self._repo_span), job, scope, Path(tmp), lock, credentials or {}): scope
                for scope in job.scope
            }
            for done in as_completed(running):
                name = repo_name(running[done])
                try:
                    done.result()
                except Exception as exc:
                    log.exception("mapping job %s: repo %s failed", job.job_id, name)
                    failures[name] = f"{type(exc).__name__}: {exc}"[:300]
                    self._update(job, lock, JobStage.FAILED, repo=name)
        self._update(job, lock, JobStage.REDUCE)
        try:
            self._check()
            self.rejoin(runtime)
        except Exception as exc:
            log.exception("mapping job %s: estate join failed", job.job_id)
            failures["estate"] = f"{type(exc).__name__}: {exc}"[:300]
        if failures:
            job.error = "; ".join(f"{k}: {v}" for k, v in sorted(failures.items()))[:1000]
        self._update(job, lock, JobStage.FAILED if failures else JobStage.DONE)

    def rejoin(self, runtime: Iterable[RuntimeFact] = (), *, refresh: evidence.Refresh | None = None) -> SystemGraph:
        """Rebuild the estate graph from every repo's latest snapshot. Cheap: no model calls."""
        with self.store.lock("estate"):  # across pods, with a shared store
            self._check()
            facts = list(runtime)
            if facts:
                self.store.add_runtime(facts)
            snapshots = self.store.snapshots()
            summaries = [s for snap in snapshots for s in snap.summaries]
            # Runtime facts about components not in the estate yet are kept, and apply once both
            # ends have been mapped.
            old = self.store.get_estate()
            sources = old.observations if old else {}
            if refresh:
                sources = evidence.merge(sources, refresh, utcnow())
            if sources:
                graph = evidence.build(summaries, sources, utcnow())
            else:
                graph = join(summaries, resolve_runtime(summaries, self.store.runtime()))
            # Bind evidence to this join. A later snapshot may arrive before the next join.
            graph.component_commits = {
                f"{s.repo}/{s.component}": snap.component_commits.get(s.component, snap.commit)
                for snap in snapshots
                for s in snap.summaries
            }
            graph.built_at = utcnow()
            self._check()
            self.store.save_estate(graph)
            return graph

    def forget(self, repo: str, authorize: Callable[[str], None] | None = None) -> bool:
        """Take a retired repo out of the estate. Its extracts stay cached."""
        with self.store.lock(f"repo:{repo}"):
            if authorize:
                snap = self.store.get_snapshot(repo)
                if snap is None:
                    return False
                authorize(snap.source)
            removed = self.store.delete_snapshot(repo)
        if removed:
            self.rejoin()
        return removed

    def _local(self, scope: RepoScope, tmp: Path, credentials: dict[str, str] | None = None) -> Path:
        if scope.repo.startswith("https://"):
            dest = tmp / uuid.uuid4().hex[:8]
            return clone(
                scope.repo,
                dest,
                None if scope.commit == "HEAD" else scope.commit,
                token=token_for(scope.repo, credentials or {}),
            )
        path = Path(scope.repo).expanduser().resolve()
        if not (path / ".git").exists():
            raise ValueError(f"{scope.repo} is not a git repository")
        return path

    def _repo_span(
        self, job: Job, scope: RepoScope, tmp: Path, lock: threading.Lock, credentials: dict[str, str]
    ) -> None:
        with telemetry.span("estate_mapper.repo", job_id=job.job_id, repo=repo_name(scope)):
            self._run_repo(job, scope, tmp, lock, credentials)

    def _run_repo(
        self, job: Job, scope: RepoScope, tmp: Path, lock: threading.Lock, credentials: dict[str, str] | None = None
    ) -> None:
        name, source = repo_name(scope), repo_source(scope)
        self._check()
        known = self.store.get_snapshot(name)
        if known is not None and known.source != source:
            raise ValueError(
                f"the estate already has a repo named {name}, mapped from {known.source}; "
                "forget it first if this one replaces it"
            )
        self._update(job, lock, JobStage.DISCOVER, repo=name)
        lessons = self.lessons(name) if self.lessons is not None else []
        path = self._local(scope, tmp, credentials)
        commit = resolve_commit(path, scope.commit)
        entries = ls_tree(path, commit)
        with blobs(path) as reader:
            inv = inventory(path, name, commit, entries, reader)
            self._check()
            self.store.save_inventory(job.job_id, inv)
            in_scope = _scoped(inv.components, scope.paths)
            trees = tree_shas(path, commit, [c.root for c in inv.components])

            self._update(job, lock, JobStage.PLAN, repo=name)
            units = [
                u
                for u in plan_units(name, entries, self.token_budget, salt=_salt(lessons))
                if in_scope is None or ((c := component_for(u, inv.components)) is not None and c.name in in_scope)
            ]
            contracts = UnitFacts()
            repo_config = UnitFacts()  # config files and deployment descriptors
            declared_soap: set[str] = set()
            for e in entries:
                if e.size >= 500_000 or is_skipped(e.path):
                    continue
                if is_contract_file(e.path):
                    contracts.extend(contract_facts(e.path, reader.read(e.blob_sha)))
                if is_config_file(e.path):
                    raw = reader.read(e.blob_sha)
                    repo_config.extend(config_facts(e.path, raw))
                    declared_soap.update(wsdl_services(e.path, raw))
            todo: list[Unit] = []
            cached = 0
            for u in units:
                rec = self.store.get_extract(u.cache_key)
                if rec is not None and rec.status == ExtractStatus.VALID:
                    cached += 1
                else:
                    todo.append(u)
            # Only the files that need mapping are read: a re-run of a large monorepo after a small
            # change reads a handful of files, not the repo.
            sources = {f.path: reader.read(f.blob_sha) for u in todo for f in u.files}
            test_literals = _test_literals(entries, inv, in_scope, reader)

        telemetry.set_current(units=len(units), cached=cached, to_map=len(todo))
        telemetry.count("units", cached, result="cached")
        problems = unit_problems(units, self.token_budget)
        roots = [c.root for c in inv.components if in_scope is None or c.name in in_scope]
        files = coverage(e for e in entries if in_scope is None or any(_under(e.path, r) for r in roots))
        with lock:
            for reason, n in files.items():
                job.counts.files[reason] = job.counts.files.get(reason, 0) + n
            job.counts.units += len(units)
            job.counts.cached += cached
            job.counts.problems += [f"{name}: {p}" for p in problems]
        self._update(job, lock, JobStage.MAP, repo=name)
        glossary = sorted({c.name for c in inv.components})
        repo_facts = _repo_facts(inv, contracts)
        works = [self._prepare(u, sources, glossary, repo_facts, lessons) for u in todo]
        self._map(works)
        with ThreadPoolExecutor(max_workers=max(1, min(self.workers, len(works) or 1))) as pool:
            for rec, w in pool.map(telemetry.bind(lambda w: (self._finish(job, w), w)), works):
                telemetry.count("units", result=rec.status.value)
                self._check()
                self.store.put_extract(rec)
                with lock:
                    job.counts.model_calls += w.calls
                    job.counts.input_tokens += w.tokens_in
                    job.counts.output_tokens += w.tokens_out
                    job.counts.batches += len(w.batches)
                    job.counts.mapped += 1
                    job.updated_at = utcnow()  # a heartbeat: the tool treats a job that stops changing as stalled
                    self.store.save_job(job)
                    if w.audited:
                        job.counts.audit_sampled += 1
                        job.counts.audit_claims += w.audited
                        job.counts.audit_agreed += w.audited - len(w.audit_rejected)
                    job.counts.findings += len(rec.findings)
                    job.counts.reviewed += rec.reviewed
                    job.counts.rejected += len(rec.rejected)
                    for path in rec.facts.parse_errors:
                        lang = language_of(path) or "unknown"
                        job.counts.parse_failures[lang] = job.counts.parse_failures.get(lang, 0) + 1
                    if rec.status == ExtractStatus.VALID:
                        job.counts.valid += 1
                    else:
                        job.counts.needs_review += 1
                self._update(job, lock)
        self.store.link_extracts(job.job_id, [u.cache_key for u in units])

        self._update(job, lock, JobStage.REDUCE, repo=name)
        records = {u.cache_key: r for u in units if (r := self.store.get_extract(u.cache_key))}
        # Contract-only services (from .proto) are not attached to a component: many components
        # carry copies of the same file. The join uses services implemented in code.
        summaries = attach_repo_facts(
            name, summarize(name, units, records, inv.components), repo_config, inv.components, in_scope
        )
        for s in summaries:
            literals = test_literals.get(s.component, set())
            s.tested_routes = sorted(
                {f"{r.method} {r.path}" for r in s.provides_routes if any(route_hit(r.path, x) for x in literals)}
            )
        commits = {s.component: commit for s in summaries}
        roots = {c.name: c.root for c in inv.components}
        fingerprints = {s.component: trees[roots[s.component]] for s in summaries if roots.get(s.component) in trees}
        # Read, merge and write the snapshot under the repo's lock, merging into the snapshot as it
        # stands now: another run of this repo (a different path scope) may have written since this
        # one started, and its components must survive this write.
        with self.store.lock(f"repo:{name}"):  # its snapshot is read, merged and written under it
            current = self.store.get_snapshot(name)
            if current is not None and current.source != source:
                raise ValueError(f"the estate now has a repo named {name} from {current.source}; not overwriting it")
            if in_scope is not None and current is not None:
                # A run over part of the repo: the rest keeps what other runs found, if it still exists.
                still = set(roots) - in_scope
                kept = [k for k in current.summaries if k.component in still]
                summaries = sorted(summaries + kept, key=lambda x: x.component)
                commits |= {k.component: current.component_commits.get(k.component, current.commit) for k in kept}
                fingerprints |= {
                    k.component: current.component_trees[k.component]
                    for k in kept
                    if k.component in current.component_trees
                }
            self._check()
            self.store.put_snapshot(
                RepoSnapshot(
                    repo=name,
                    source=source,
                    commit=commit,
                    job_id=job.job_id,
                    data_class=job.data_class,
                    units=len(units),
                    needs_review=sum(1 for r in records.values() if r.status == ExtractStatus.NEEDS_REVIEW),
                    owners=inv.owners,
                    components_discovered=sorted(roots),
                    component_commits=commits,
                    component_trees=fingerprints,
                    test_files=_test_files(entries, inv),
                    repo_paths=[e.path for e in entries],
                    declared=DeclaredContracts(
                        routes=sorted({f"{r.method} {r.path}" for r in contracts.routes}),
                        grpc=sorted({g.service for g in contracts.grpc_services}),
                        soap=sorted(declared_soap),
                    ),
                    summaries=summaries,
                )
            )
        self._update(job, lock, JobStage.DONE, repo=name)

    def _prepare(
        self, unit: Unit, sources: dict[str, bytes], glossary: list[str], repo_facts: list[str], lessons: list[str]
    ) -> _Work:
        code = {f.path: sources[f.path].decode("utf-8", "replace") for f in unit.files}
        facts = UnitFacts()
        for f in unit.files:
            facts.extend(facts_for(f.path, f.language, sources[f.path]))
        req = MapRequest(unit=unit, code=code, glossary=glossary, repo_facts=repo_facts, facts=facts, lessons=lessons)
        return _Work(unit=unit, req=req, model=self.client.model)

    def _apply(self, w: _Work, resp: MapResponse, round_: int) -> None:
        w.attempts += 1
        w.round = round_
        w.model = resp.model
        w.calls += 1 if resp.model != "stub" else 0
        w.tokens_in += resp.input_tokens
        w.tokens_out += resp.output_tokens
        if resp.model != "stub":
            telemetry.count("model_calls", model=resp.model)
        telemetry.count("tokens", resp.input_tokens, direction="input")
        telemetry.count("tokens", resp.output_tokens, direction="output")
        if resp.batch and resp.batch not in w.batches:
            w.batches.append(resp.batch)
        if resp.error:
            w.errors = [resp.error]
            return
        w.extract, w.errors = validate(resp.data, w.req.code, w.req.facts)

    def _live(self, w: _Work, round_: int) -> None:
        while w.extract is None and w.attempts <= self.retries:
            w.req.errors = w.errors
            with self._calls, telemetry.span("estate_mapper.model_call", attempt=w.attempts + 1) as s:
                self._check()
                resp = self.client.extract(w.req)
                telemetry.set_attrs(
                    s,
                    model=resp.model,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    outcome="error" if resp.error else "ok",
                )
            self._apply(w, resp, round_)
            round_ += 1

    def _map(self, works: list[_Work]) -> None:
        """Map every unit: live, one call each (in parallel under the cap); or in batch rounds,
        where each round sends the units still without a valid record, with their errors, and a
        small round or the last one goes live."""
        batch_ok = self.batch and hasattr(self.client, "extract_batch")
        round_ = 1
        while batch_ok:
            pending = [w for w in works if w.extract is None and w.attempts <= self.retries]
            if not pending or len(pending) < self.batch_min or round_ > self.retries:
                break
            for w in pending:
                w.req.errors = w.errors
            self._check()
            for w, resp in zip(pending, self.client.extract_batch([w.req for w in pending]), strict=True):
                self._apply(w, resp, round_)
            round_ += 1
        pending = [w for w in works if w.extract is None and w.attempts <= self.retries]
        with ThreadPoolExecutor(max_workers=max(1, min(self.workers, len(pending) or 1))) as pool:
            list(pool.map(telemetry.bind(lambda w: self._live(w, round_)), pending))

    def _finish(self, job: Job, w: _Work) -> ExtractRecord:
        """Review and audit a mapped unit, and make its record."""
        extract, errors = w.extract, list(w.errors)
        rejected: list[str] = []
        reviewed = 0
        if extract is not None and self.reviewer is not None:
            self._check()
            reviewed, rejected, tin, tout = review.check(
                self.reviewer, review.high_stakes(extract, job.data_class), w.req.code
            )
            w.tokens_in, w.tokens_out = w.tokens_in + tin, w.tokens_out + tout
            if review.sampled(w.unit.cache_key, self.audit_rate):
                self._check()
                n, w.audit_rejected, tin, tout = review.check(self.reviewer, review.all_claims(extract), w.req.code)
                w.audited = n
                w.tokens_in, w.tokens_out = w.tokens_in + tin, w.tokens_out + tout
            if rejected:
                errors += [f"reviewer: {r}" for r in rejected]
        valid = extract is not None and not rejected
        return ExtractRecord(
            cache_key=w.unit.cache_key,
            repo=w.unit.repo,
            unit_id=w.unit.unit_id,
            files=[f.path for f in w.unit.files],
            est_tokens=w.unit.est_tokens,
            status=ExtractStatus.VALID if valid else ExtractStatus.NEEDS_REVIEW,
            extract=extract,
            facts=w.req.facts,
            errors=errors,
            attempts=max(1, w.attempts),
            model=w.model,
            data_class=job.data_class,
            findings=parser_findings(extract, w.req.facts) if extract is not None and w.model != "stub" else [],
            reviewed=reviewed,
            rejected=rejected,
            batch=w.batches[-1] if w.batches else None,
            round=w.round,
        )


@dataclass
class _Work:
    """One unit through map, validation and review."""

    unit: Unit
    req: MapRequest
    model: str
    extract: UnitExtract | None = None
    errors: list[str] = field(default_factory=list)
    attempts: int = 0
    round: int = 1
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    batches: list[str] = field(default_factory=list)
    audited: int = 0
    audit_rejected: list[str] = field(default_factory=list)


def _salt(lessons: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(lessons)).encode()).hexdigest()[:16] if lessons else ""


def _under(path: str, root: str) -> bool:
    return root in ("", ".") or path == root or path.startswith(root + "/")


def _scoped(components, paths: list[str]) -> set[str] | None:
    """The components a path-scoped run covers: those whose directory a glob names, or that sit under
    a directory one names ("services/payments/**", "services/payments", "apps/*")."""
    if not paths:
        return None
    found = set()
    for c in components:
        root = "" if c.root == "." else c.root
        for p in paths:
            base = p.strip("/").removesuffix("/**").removesuffix("/*").removesuffix("**")
            if fnmatch.fnmatch(root, p.strip("/")) or root == base or (base and root.startswith(base + "/")):
                found.add(c.name)
    if not found:
        raise ValueError(f"no component under {', '.join(paths)}")
    return found


_PATH_LITERAL = re.compile(rb"""["'`](/[A-Za-z0-9_\-./{}:$]*)""")


def _test_literals(entries, inv: RepoInventory, scope: set[str] | None, reader) -> dict[str, set[str]]:
    """Path-like string literals in each component's test files ("/owners/1", "/api/orders"): the
    routes its tests call, through MockMvc, a test client or plain HTTP."""
    out: dict[str, set[str]] = {}
    for e in entries:
        if not is_test_path(e.path) or Path(e.path).suffix not in SOURCE_EXTENSIONS or e.size > 200_000:
            continue
        comp = component_for_path(e.path, inv.components)
        name = comp.name if comp else inv.repo
        if scope is not None and name not in scope:
            continue
        found = {m.group(1).decode("utf-8", "replace") for m in _PATH_LITERAL.finditer(reader.read(e.blob_sha))}
        out.setdefault(name, set()).update(p for p in found if len(p) > 1)
    return out


def route_hit(route: str, literal: str) -> bool:
    """A test's path literal calls a route: same segments, where a route parameter takes any value
    ("/owners/{param}" is hit by "/owners/1" and by "/owners/{id}")."""
    want = normalize_route(route).strip("/").split("/")
    got = normalize_route(literal).strip("/").split("/")
    return len(want) == len(got) and all(w == g or w == "{param}" for w, g in zip(want, got, strict=True))


def parser_findings(extract, facts: UnitFacts) -> list[str]:
    """What the model found that the parsers didn't: routes and calls the code shows (validation
    already checked that) but no parser reported. Each is a parser gap to fix."""
    routes = {normalize_route(r.path) for r in facts.routes} | {f"{g.service}" for g in facts.grpc_services}
    targets = {c.target.lower() for c in facts.clients} | {t.name.lower() for t in facts.topics}
    targets |= {e.table.lower() for e in facts.entities}
    out = [
        f"route {ep.method.upper()} {ep.path}"
        for ep in extract.endpoints
        if ep.method.upper() != "RPC" and normalize_route(ep.path) not in routes
    ]
    out += [
        f"{c.kind} {c.target}"
        for c in extract.outbound_calls
        if c.kind != "other" and c.target.lower() not in targets and not any(c.target.lower() in t for t in targets)
    ]
    return out


def unit_problems(units: list[Unit], budget: int) -> list[str]:
    """Run invariants: every file in exactly one unit, and no unit over budget unless it is one file."""
    problems = []
    seen: dict[str, str] = {}
    for u in units:
        for f in u.files:
            if f.path in seen:
                problems.append(f"{f.path} is in units {seen[f.path]} and {u.unit_id}")
            seen[f.path] = u.unit_id
        if u.est_tokens > budget and len(u.files) > 1:
            problems.append(f"unit {u.unit_id} is {u.est_tokens} tokens, over the budget of {budget}")
    return problems


def _test_files(entries, inv: RepoInventory) -> dict[str, int]:
    counts: dict[str, int] = {}
    for e in entries:
        if is_test_path(e.path) and Path(e.path).suffix in SOURCE_EXTENSIONS:
            comp = component_for_path(e.path, inv.components)
            name = comp.name if comp else inv.repo
            counts[name] = counts.get(name, 0) + 1
    return counts


def _repo_facts(inv: RepoInventory, contracts: UnitFacts) -> list[str]:
    lines = [f"components: {', '.join(c.name for c in inv.components) or 'none'}"]
    for g in {g.service: g for g in contracts.grpc_services}.values():
        lines.append(f"gRPC service {g.service}: {', '.join(g.methods)}")
    for r in contracts.routes[:200]:
        lines.append(f"OpenAPI {r.method} {r.path}")
    for e in {e.table: e for e in contracts.entities}.values():
        lines.append(f"table {e.table}")
    return lines
