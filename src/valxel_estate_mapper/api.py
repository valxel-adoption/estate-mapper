"""The jobs API the Valxel SDLC tool calls. Jobs run in the background; the tool waits on them the
way it waits on CI and deploys, by polling `GET /v1/jobs/{id}` until the stage is done or failed.

There is one graph per estate. Each job replaces the snapshots of the repos it maps and rebuilds
the estate graph from every repo's latest snapshot, so batches of repos build up one graph.

Shared deployments require scoped access tokens. The verified workspace selects the store.
Only the standalone single-estate mode accepts the local key. See README for enrollment."""

from __future__ import annotations

import hmac
import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from . import __version__, catalog, evidence, levels, planning, queries, readiness, telemetry
from .access import MANAGE, SCOPES, WORKSPACE, GrantBody, Verifier, job_guard
from .jobs import Runner, new_job
from .models import ExtractStatus, Job, RepoScope, RuntimeFact
from .store import Store


class JobRequest(BaseModel):
    scope: list[RepoScope] = Field(min_length=1, max_length=200)
    data_class: str = "general"
    runtime: list[RuntimeFact] = []
    # "<host>/<org>" -> a read-only token for this job's repos in that org; used to clone, never stored.
    credentials: dict[str, str] = Field(default_factory=dict, max_length=50)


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
        if not WORKSPACE.fullmatch(workspace):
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


def _estate(request: Request) -> Estate:
    """The estate a request is about: the app's one, or its verified workspace's."""
    st = request.app.state
    if st.workspaces is None:
        return Estate(st.store, st.runner)
    try:
        return st.workspaces.get(request.state.access.workspace)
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
    """One estate (`store`, `runner`), or one per workspace (`workspaces`), chosen by signed claim."""
    if workspaces is None and (store is None or runner is None):
        raise ValueError("create_app needs a store and runner, or workspaces")
    key = api_key if api_key is not None else os.environ.get("VALXEL_ESTATE_MAPPER_API_KEY", "")
    backend = workspaces.make_store if workspaces else None
    verifier = Verifier.configured(backend) if workspaces is not None else None
    root_env = os.environ.get("VALXEL_ESTATE_MAPPER_REPO_ROOT")
    root = repo_root or (Path(root_env).resolve() if root_env else None)
    pool = ThreadPoolExecutor(max_workers=int(os.environ.get("VALXEL_ESTATE_MAPPER_JOB_WORKERS", "2")))
    app = FastAPI(title="Valxel Estate Mapper", version=__version__)
    app.state.store, app.state.runner, app.state.workspaces = store, runner, workspaces
    if store is not None:
        from .jobs import fail_interrupted

        fail_interrupted(store)

    def require(scope: str):
        def auth(request: Request, authorization: str = Header(default="")) -> None:
            if verifier is not None:
                request.state.access = verifier.authenticate(request, scope)
                return
            if not key:
                raise HTTPException(503, "VALXEL_ESTATE_MAPPER_API_KEY is not set")
            token = authorization.removeprefix("Bearer ").strip()
            if not hmac.compare_digest(token.encode(), key.encode()):
                raise HTTPException(401, "bad or missing token")

        return Depends(auth)

    if backend is not None:

        def change(request: Request, body: GrantBody | None) -> None:
            access = request.state.access
            actor = {"sub": access.sub, "client_id": access.client_id}
            record = None
            if body is not None:
                if (
                    not body.sub.strip()
                    or not body.client_id.strip()
                    or body.expires <= time.time()
                    or not body.scopes
                    or not set(body.scopes) <= SCOPES
                    or any(not repo.strip() for repo in body.repos)
                ):
                    raise HTTPException(422, "invalid approval")
                record = dict(body.model_dump(), workspace=access.workspace)
            try:
                saved = backend(access.workspace).change_grant(access.grant_id, record, actor)
            except Exception:
                raise HTTPException(503, "grant store unavailable") from None
            if not saved:
                raise HTTPException(409, "use a new grant ID")
            logging.getLogger(__name__).info(
                "grant.%s workspace=%r grant_id=%r actor=%r",
                "issued" if record else "withdrawn",
                access.workspace,
                access.grant_id,
                actor,
            )

        @app.put("/v1/grants/{grant_id}", status_code=204, dependencies=[require(MANAGE)])
        def issue_grant(grant_id: str, body: GrantBody, request: Request) -> None:
            change(request, body)

        @app.delete("/v1/grants/{grant_id}", status_code=204, dependencies=[require(MANAGE)])
        def withdraw_grant(grant_id: str, request: Request) -> None:
            change(request, None)

    def found(fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except queries.NotFound as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/v1/jobs", status_code=202, dependencies=[require("jobs.start")])
    def start(req: JobRequest, e: E, request: Request) -> Job:
        runner = e.runner
        if verifier is not None:
            runner = runner.guarded(job_guard(request.state.access, req.scope, bool(req.runtime)))
        for s in req.scope:
            _check_repo(s, root)
        job = new_job(req.scope, req.data_class)
        e.store.save_job(job)
        parent = telemetry.extract(request.headers)  # the tool's span: this job's spans join its trace
        pool.submit(runner.run, job, req.runtime, dict(req.credentials), parent)
        return job

    @app.get("/v1/jobs", dependencies=[require("jobs.read")])
    def jobs(e: E) -> list[Job]:
        return e.store.list_jobs()

    @app.get("/v1/jobs/{job_id}", dependencies=[require("jobs.read")])
    def job(job_id: str, e: E) -> Job:
        j = e.store.get_job(job_id)
        if j is None:
            raise HTTPException(404, "no such job")
        return j

    @app.get("/v1/jobs/{job_id}/inventory", dependencies=[require("jobs.read")])
    def inventory(job_id: str, e: E) -> list[dict[str, Any]]:
        return [i.model_dump(mode="json") for i in e.store.inventories(job_id)]

    @app.get("/v1/jobs/{job_id}/extracts", dependencies=[require("jobs.read")])
    def extracts(job_id: str, e: E, status: ExtractStatus | None = None) -> list[dict[str, Any]]:
        return [r.model_dump(mode="json") for r in e.store.extracts_for(job_id) if status is None or r.status == status]

    @app.get("/v1/jobs/{job_id}/manifest", dependencies=[require("jobs.read")])
    def manifest(job_id: str, e: E) -> dict[str, Any]:
        return found(queries.job_manifest, e.store, job_id)

    @app.get("/v1/estate/findings", dependencies=[require("estate.read")])
    def estate_findings(e: E) -> dict[str, Any]:
        return found(queries.findings, e.store)

    @app.get("/v1/estate/levels", dependencies=[require("estate.read")])
    def estate_levels(e: E, domain: str | None = None) -> dict[str, Any]:
        return found(levels.level_report, e.store, domain)

    @app.get("/v1/estate/graph", dependencies=[require("estate.read")])
    def estate_graph(e: E) -> dict[str, Any]:
        return found(queries.estate_graph, e.store).model_dump(mode="json")

    @app.get("/v1/estate/coverage", dependencies=[require("estate.read")])
    def estate_coverage(e: E) -> dict[str, Any]:
        return found(queries.coverage, e.store)

    @app.post("/v1/estate/runtime", dependencies=[require("runtime.publish")])
    def add_runtime(facts: RuntimeFacts | evidence.Refresh, e: E, request: Request) -> dict[str, Any]:
        runner = e.runner
        if verifier is not None:
            runner = runner.guarded(lambda: request.state.access.authorize({"runtime.publish"}))
        if isinstance(facts, evidence.Refresh):
            try:
                with telemetry.span("estate_mapper.refresh", telemetry.extract(request.headers)) as span:
                    graph = runner.rejoin(refresh=facts)
                    n = sum(len(batch.facts) for batch in facts.sources)
                    telemetry.set_attrs(span, facts=n, complete=all(b.complete for b in facts.sources))
            except evidence.InvalidRefresh as exc:
                raise HTTPException(409, str(exc)) from exc
            return {
                "facts": n,
                "edges": len(graph.edges),
                "sources": evidence.status(graph.observations, evidence.utcnow()),
            }
        graph = runner.rejoin(facts)
        return {"facts": len(facts), "edges": len(graph.edges)}

    @app.get("/v1/estate/health", dependencies=[require("estate.read")])
    def monitoring(e: E) -> dict[str, Any]:
        return evidence.health_report(e.store)

    @app.delete("/v1/estate/repos/{repo:path}", status_code=204, dependencies=[require("estate.delete")])
    def forget_repo(repo: str, e: E, request: Request) -> None:
        def authorize(source: str) -> None:
            if verifier is not None:
                request.state.access.authorize({"estate.delete"}, (source,))

        if not e.runner.forget(repo, authorize):
            raise HTTPException(404, f"{repo} is not in the estate")

    @app.post("/v1/estate/catalog/draft", dependencies=[require("estate.read")])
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

    @app.post("/v1/estate/plan", dependencies=[require("estate.read")])
    def approved_plan(e: E, body: ApprovedPlanRequest) -> dict[str, Any]:
        """Plan from the tool's reviewed component assignments, scoped to this workspace."""
        result = found(planning.plan, e.store, body.domain, body.program, approved=body.components)
        result["brief"]["mapping_revision"] = body.revision
        return result

    @app.get("/v1/estate/plan", dependencies=[require("estate.read")])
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

    @app.post("/v1/readiness", dependencies=[require("estate.read")])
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

    @app.get("/v1/query/capabilities", dependencies=[require("estate.read")])
    def capabilities(e: E, q: str = Query(min_length=1, max_length=200)) -> list[dict[str, Any]]:
        return found(queries.find_capability, e.store, q)

    @app.get("/v1/query/consumers", dependencies=[require("estate.read")])
    def consumers(e: E, of: str = Query(min_length=1, max_length=300)) -> dict[str, Any]:
        return found(queries.consumers_of, e.store, of)

    @app.get("/v1/query/impact", dependencies=[require("estate.read")])
    def impact(
        e: E, of: str = Query(min_length=1, max_length=300), depth: int = Query(2, ge=1, le=5)
    ) -> dict[str, Any]:
        return found(queries.impact_of_change, e.store, of, depth)

    @app.get("/v1/query/external", dependencies=[require("estate.read")])
    def external(e: E, of: str | None = Query(None, max_length=300)) -> dict[str, Any]:
        return found(queries.external_systems, e.store, of)

    @app.get("/v1/query/repos/{repo:path}/status", dependencies=[require("estate.read")])
    def repo_status(repo: str, e: E) -> dict[str, Any]:
        return queries.repo_status(e.store, repo)

    return app
