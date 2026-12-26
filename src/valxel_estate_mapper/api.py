"""The jobs API the Valxel SDLC tool calls. Jobs run in the background; the tool waits on them the
way it waits on CI and deploys, by polling `GET /v1/jobs/{id}` until the stage is done or failed.

There is one graph per estate. Each job replaces the snapshots of the repos it maps and rebuilds
the estate graph from every repo's latest snapshot, so batches of repos build up one graph.

Every route but /healthz needs `Authorization: Bearer <VALXEL_ESTATE_MAPPER_API_KEY>`: the tool's own key
for this service, read from its secret store and never given to an agent session. Local repositories
must sit under VALXEL_ESTATE_MAPPER_REPO_ROOT; anything else must be an https URL, cloned shallow, with the
read-only token the tool minted for the job (`credentials`), which is never stored.

Served for the Valxel tool (`serve --per-workspace`), each workspace (one customer's estate) has its
own store under the root, named by the `X-Valxel-Workspace` header on every request: one workspace's
jobs, graph and drafts are never read through another's."""

from __future__ import annotations

import hmac
import os
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import __version__, catalog, evidence, levels, planning, queries, readiness, telemetry
from .jobs import Runner, new_job
from .models import ExtractStatus, Job, RepoScope, RuntimeFact
from .store import Store


class JobRequest(BaseModel):
    scope: list[RepoScope] = Field(min_length=1, max_length=200)
    data_class: str = "general"
    runtime: list[RuntimeFact] = []
    # "<host>/<org>" -> a read-only token for this job's repos in that org; used to clone, never stored.
    credentials: dict[str, str] = Field(default_factory=dict, max_length=50)


_WORKSPACE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


@dataclass
class Estate:
    store: Store
    runner: Runner


class Workspaces:
    """One store and runner per workspace: the tool's tenants never share a graph. The store is a
    directory under `root` (FileStore, one pod), or `make_store(workspace)`: PostgresStore, which any
    pod can serve."""

    def __init__(
        self,
        root: Path | None,
        make_runner: Callable[[Store], Runner],
        *,
        make_store: Callable[[str], Store] | None = None,
    ) -> None:
        if root is None and make_store is None:
            raise ValueError("Workspaces needs a root or make_store")
        self.root, self.make_runner, self.make_store = root, make_runner, make_store
        self._open: dict[str, Estate] = {}
        self._lock = threading.Lock()

    def get(self, workspace: str) -> Estate:
        if not _WORKSPACE.match(workspace):
            raise ValueError(f"not a workspace id: {workspace!r}")
        with self._lock:
            if workspace not in self._open:
                from .jobs import fail_interrupted
                from .store import FileStore

                store = self.make_store(workspace) if self.make_store else FileStore(self.root / workspace)
                fail_interrupted(store)
                self._open[workspace] = Estate(store, self.make_runner(store))
            return self._open[workspace]


RuntimeFacts = Annotated[list[RuntimeFact], Field(max_length=10_000)]


class DraftRequest(BaseModel):
    prefix: str = ""  # enterprise prefix stripped from organization names ("acme-")
    overrides: dict[str, str] = {}  # repo -> domain, for repos outside the one-organization-per-domain layout
    existing: dict[str, dict[str, Any]] = {}  # domain -> its current catalog.yaml, so owners' work is kept
    owners_as_domains: bool = False  # a component's domain is the team CODEOWNERS gives its directory


class ApprovedPlanRequest(BaseModel):
    domain: str = Field(pattern=r"^[a-z][a-z0-9-]{0,39}$")
    program: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    revision: str = Field(min_length=1, max_length=128)
    components: dict[str, str] = Field(min_length=1)


class ReadinessRequest(BaseModel):
    repo: str
    components: list[str] | None = None  # default: every component in the repo
    head: str | None = None  # head of the default branch; read from the repo when omitted
    catalog: list[dict[str, Any]] | None = None  # the domain catalog's component entries
    adapter: dict[str, Any] | None = None  # {"name": ..., "capabilities": {"change_set_envs": bool, ...}}


def _estate(request: Request, x_valxel_workspace: str = Header(default="")) -> Estate:
    """The estate a request is about: the app's one, or its workspace's (X-Valxel-Workspace)."""
    st = request.app.state
    if st.workspaces is None:
        return Estate(st.store, st.runner)
    try:
        return st.workspaces.get(x_valxel_workspace)
    except ValueError as exc:
        raise HTTPException(400, "X-Valxel-Workspace must name the workspace") from exc


E = Annotated[Estate, Depends(_estate)]


def _check_repo(scope: RepoScope, root: Path | None) -> None:
    if scope.repo.startswith("https://"):
        return
    if root is None:
        raise HTTPException(
            400, "local repositories are disabled: set VALXEL_ESTATE_MAPPER_REPO_ROOT, or pass an https URL"
        )
    path = Path(scope.repo).expanduser().resolve()
    if not path.is_relative_to(root):
        raise HTTPException(400, f"{scope.repo} is outside the allowed repository root")


def create_app(
    store: Store | None = None,
    runner: Runner | None = None,
    *,
    workspaces: Workspaces | None = None,
    api_key: str | None = None,
    repo_root: Path | None = None,
) -> FastAPI:
    """One estate (`store`, `runner`), or one per workspace (`workspaces`), chosen by X-Valxel-Workspace."""
    if workspaces is None and (store is None or runner is None):
        raise ValueError("create_app needs a store and runner, or workspaces")
    key = api_key if api_key is not None else os.environ.get("VALXEL_ESTATE_MAPPER_API_KEY", "")
    root_env = os.environ.get("VALXEL_ESTATE_MAPPER_REPO_ROOT")
    root = repo_root or (Path(root_env).resolve() if root_env else None)
    pool = ThreadPoolExecutor(max_workers=int(os.environ.get("VALXEL_ESTATE_MAPPER_JOB_WORKERS", "2")))
    app = FastAPI(title="Valxel Estate Mapper", version=__version__)
    app.state.store, app.state.runner, app.state.workspaces = store, runner, workspaces
    if store is not None:
        from .jobs import fail_interrupted

        fail_interrupted(store)

    def auth(authorization: str = Header(default="")) -> None:
        if not key:
            raise HTTPException(503, "VALXEL_ESTATE_MAPPER_API_KEY is not set")
        token = authorization.removeprefix("Bearer ").strip()
        if not hmac.compare_digest(token.encode(), key.encode()):
            raise HTTPException(401, "bad or missing token")

    def found(fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except queries.NotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/jobs", status_code=202, dependencies=[Depends(auth)])
    def start(req: JobRequest, e: E, request: Request) -> Job:
        for s in req.scope:
            _check_repo(s, root)
        job = new_job(req.scope, req.data_class)
        e.store.save_job(job)
        parent = telemetry.extract(request.headers)  # the tool's span: this job's spans join its trace
        pool.submit(e.runner.run, job, req.runtime, dict(req.credentials), parent)
        return job

    @app.get("/v1/jobs", dependencies=[Depends(auth)])
    def jobs(e: E) -> list[Job]:
        return e.store.list_jobs()

    @app.get("/v1/jobs/{job_id}", dependencies=[Depends(auth)])
    def job(job_id: str, e: E) -> Job:
        j = e.store.get_job(job_id)
        if j is None:
            raise HTTPException(404, "no such job")
        return j

    @app.get("/v1/jobs/{job_id}/inventory", dependencies=[Depends(auth)])
    def inventory(job_id: str, e: E) -> list[dict[str, Any]]:
        return [i.model_dump(mode="json") for i in e.store.inventories(job_id)]

    @app.get("/v1/jobs/{job_id}/extracts", dependencies=[Depends(auth)])
    def extracts(job_id: str, e: E, status: ExtractStatus | None = None) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in e.store.extracts_for(job_id) if status is None or r.status == status]

    @app.get("/v1/jobs/{job_id}/manifest", dependencies=[Depends(auth)])
    def manifest(job_id: str, e: E) -> dict[str, Any]:
        return found(queries.job_manifest, e.store, job_id)

    @app.get("/v1/estate/findings", dependencies=[Depends(auth)])
    def estate_findings(e: E) -> dict[str, Any]:
        return found(queries.findings, e.store)

    @app.get("/v1/estate/levels", dependencies=[Depends(auth)])
    def estate_levels(e: E, domain: str | None = None) -> dict[str, Any]:
        return found(levels.level_report, e.store, domain)

    @app.get("/v1/estate/graph", dependencies=[Depends(auth)])
    def estate_graph(e: E) -> dict[str, Any]:
        return found(queries.estate_graph, e.store).model_dump(mode="json")

    @app.get("/v1/estate/coverage", dependencies=[Depends(auth)])
    def estate_coverage(e: E) -> dict[str, Any]:
        return found(queries.coverage, e.store)

    @app.post("/v1/estate/runtime", dependencies=[Depends(auth)])
    def add_runtime(facts: RuntimeFacts | evidence.Refresh, e: E, request: Request) -> dict[str, Any]:
        if isinstance(facts, evidence.Refresh):
            try:
                with telemetry.span("estate_mapper.refresh", telemetry.extract(request.headers)) as span:
                    graph = e.runner.rejoin(refresh=facts)
                    n = sum(len(batch.facts) for batch in facts.sources)
                    telemetry.set_attrs(span, facts=n, complete=all(b.complete for b in facts.sources))
            except evidence.InvalidRefresh as exc:
                raise HTTPException(409, str(exc)) from exc
            return {
                "facts": n,
                "edges": len(graph.edges),
                "sources": evidence.status(graph.observations, evidence.utcnow()),
            }
        graph = e.runner.rejoin(facts)
        return {"facts": len(facts), "edges": len(graph.edges)}

    @app.get("/v1/estate/health", dependencies=[Depends(auth)])
    def monitoring(e: E) -> dict[str, Any]:
        return evidence.health_report(e.store)

    @app.delete("/v1/estate/repos/{repo:path}", status_code=204, dependencies=[Depends(auth)])
    def forget_repo(repo: str, e: E) -> None:
        if not e.runner.forget(repo):
            raise HTTPException(404, f"{repo} is not in the estate")

    @app.post("/v1/estate/catalog/draft", dependencies=[Depends(auth)])
    def draft_catalog(req: DraftRequest, e: E) -> dict[str, Any]:
        try:
            return found(
                catalog.draft,
                e.store,
                prefix=req.prefix,
                overrides=req.overrides,
                existing=req.existing,
                owners_as_domains=req.owners_as_domains,
            )
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.post("/v1/estate/plan", dependencies=[Depends(auth)])
    def approved_plan(e: E, body: ApprovedPlanRequest) -> dict[str, Any]:
        """Plan from the tool's reviewed component assignments, scoped to this workspace."""
        result = found(planning.plan, e.store, body.domain, body.program, approved=body.components)
        result["brief"]["mapping_revision"] = body.revision
        return result

    @app.get("/v1/estate/plan", dependencies=[Depends(auth)])
    def estate_plan(
        e: E,
        domain: str = Query(min_length=1, max_length=100),
        program: str = Query(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$"),
        path: str = Query("rebuild", pattern="^(rebuild|raise)$"),
        level: str = Query("L2", pattern="^L[0-4]$"),
    ) -> dict[str, Any]:
        """A domain's draft modernization plan: its brief and packages, in order. A draft: the tool
        turns its packages into a program's steps, and the program's G1-P approves it."""
        return found(planning.plan, e.store, domain, program, path=path, level=level)

    @app.post("/v1/readiness", dependencies=[Depends(auth)])
    def check_readiness(req: ReadinessRequest, e: E) -> dict[str, Any]:
        return found(
            readiness.readiness,
            e.store,
            req.repo,
            components=req.components,
            head=req.head,
            catalog=req.catalog,
            adapter=req.adapter,
        )

    @app.get("/v1/query/capabilities", dependencies=[Depends(auth)])
    def capabilities(e: E, q: str = Query(min_length=1, max_length=200)) -> list[dict[str, Any]]:
        return found(queries.find_capability, e.store, q)

    @app.get("/v1/query/consumers", dependencies=[Depends(auth)])
    def consumers(e: E, of: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
        return found(queries.consumers_of, e.store, of)

    @app.get("/v1/query/impact", dependencies=[Depends(auth)])
    def impact(
        e: E, of: str = Query(min_length=1, max_length=300), depth: int = Query(2, ge=1, le=5)
    ) -> dict[str, Any]:
        return found(queries.impact_of_change, e.store, of, depth)

    @app.get("/v1/query/external", dependencies=[Depends(auth)])
    def external(e: E, of: str | None = Query(None, max_length=300)) -> dict[str, Any]:
        return found(queries.external_systems, e.store, of)

    @app.get("/v1/query/repos/{repo:path}/status", dependencies=[Depends(auth)])
    def repo_status(repo: str, e: E) -> dict[str, Any]:
        return queries.repo_status(e.store, repo)

    return app
