"""valxel-estate-mapper: run a job locally, serve the jobs API, or serve the MCP tools.

valxel-estate-mapper run ../microservices-demo --store .estate-mapper      # offline, parser facts only
valxel-estate-mapper run https://github.com/org/repo --live          # through the LLM gateway
valxel-estate-mapper estate --store .estate-mapper                         # what the estate graph covers
valxel-estate-mapper estate --store .estate-mapper --forget org/old-repo   # take a retired repo out
valxel-estate-mapper catalog --store .estate-mapper --out drafts --prefix acme-   # draft domain maps and catalogs
valxel-estate-mapper ready acme-orders/api --store .estate-mapper --catalog catalog.yaml   # readiness check
valxel-estate-mapper run https://github.com/org/repo --live --batch --review   # batches, reviewer
valxel-estate-mapper manifest JOB --store .estate-mapper                   # every unit a job covered
valxel-estate-mapper findings --store .estate-mapper                       # parser gaps: model-found, runtime-only
valxel-estate-mapper levels --store .estate-mapper --domain payments       # which levels the record supports
valxel-estate-mapper plan --store .estate-mapper --domain payments --program pay-2027 --out ../estate-governance
valxel-estate-mapper eval --live --confirmed-only --min-recall 0.8   # score a prompt and model on the eval set
valxel-estate-mapper feedback lessons --governance ../payments-governance --repo acme-payments/ledger
valxel-estate-mapper serve --store /var/lib/estate-mapper                  # the jobs API
valxel-estate-mapper mcp --store /var/lib/estate-mapper                    # MCP tools over stdio
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

from . import catalog, evals, feedback, levels, planning, queries, readiness
from .extract import ExtractionClient, GatewayClient, StubClient
from .jobs import Runner, new_job
from .models import RepoScope, RuntimeFact
from .review import GatewayReviewer, StubReviewer
from .store import FileStore, InMemoryStore, Store


def _store(path: str | None) -> Store:
    return FileStore(Path(path)) if path else InMemoryStore()


def _client(live: bool, job_labels: dict[str, str] | None = None) -> ExtractionClient:
    return GatewayClient(labels=job_labels) if live else StubClient()


def _yaml(path: str | None) -> dict | None:
    import yaml

    return yaml.safe_load(Path(path).read_text()) if path else None


def _summary(store: Store, job_id: str) -> dict:
    job = store.get_job(job_id)
    graph = store.get_estate()
    assert job is not None
    out: dict = {
        "job_id": job.job_id,
        "stage": job.stage.value,
        "error": job.error,
        "repos": {k: v.value for k, v in job.repos.items()},
        "counts": job.counts.model_dump(),
    }
    if graph is not None:
        out["components"] = [f"{c.repo}/{c.component}" for c in graph.components]
        out["edges"] = [
            f"{e.source} -> {e.target} [{e.kind.value}] {e.detail} ({e.runtime.value})" for e in graph.edges
        ]
        out["unresolved"] = [f"{e.source} -> ? [{e.kind.value}] {e.detail}" for e in graph.unresolved_calls]
        out["shared_tables"] = graph.shared_tables
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="valxel-estate-mapper", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run an Estate Mapper job and print the system graph")
    run.add_argument("repos", nargs="+", help="local git repos or https URLs; append @rev to pin a commit")
    run.add_argument("--store", help="directory to keep extracts in, so re-runs skip unchanged units")
    run.add_argument("--live", action="store_true", help="map through the LLM gateway instead of parser facts alone")
    run.add_argument("--data-class", default="general")
    run.add_argument("--runtime", help="JSON file of runtime facts (edges seen at runtime) to reconcile against")
    run.add_argument("--workers", type=int, default=None, help="units mapped at once within a repo (default: the cap)")
    run.add_argument(
        "--path",
        action="append",
        default=[],
        help="map only components under this path (repeatable; globs like services/payments/**)",
    )
    run.add_argument("--repo-workers", type=int, default=3, help="repos mapped at once")
    run.add_argument("--max-in-flight", type=int, default=16, help="model calls in flight at once, across repos")
    run.add_argument("--batch", action="store_true", help="map as Message Batches through the gateway, in rounds")
    run.add_argument("--batch-min", type=int, default=20, help="a round with fewer units than this goes live")
    run.add_argument("--review", action="store_true", help="check rules and decisions with the claim reviewer")
    run.add_argument("--audit-rate", type=float, default=0.0, help="share of accepted units to audit (0 to 1)")
    run.add_argument("--feedback", help="a governance checkout whose feedback/ holds owners' corrections")
    run.add_argument("--prefix", default="", help="enterprise prefix, for finding a repo's domain")
    run.add_argument("--overrides", help="YAML mapping repo -> domain")

    man = sub.add_parser("manifest", help="every unit a job covered, with its outcome")
    man.add_argument("job")
    man.add_argument("--store", required=True)

    fnd = sub.add_parser("findings", help="parser gaps: what the model found and parsers missed; runtime-only edges")
    fnd.add_argument("--store", required=True)

    lv = sub.add_parser("levels", help="which conformance levels each domain's record supports")
    lv.add_argument("--store", required=True)
    lv.add_argument("--domain")
    lv.add_argument("--prefix", default="")
    lv.add_argument("--overrides", help="YAML mapping repo -> domain")

    pl = sub.add_parser("plan", help="draft a program: scored capabilities in order, as work packages")
    pl.add_argument("--store", required=True)
    pl.add_argument("--domain", required=True)
    pl.add_argument("--program", required=True)
    pl.add_argument("--out", required=True, help="writes programs/<id>/ here (an estate-governance checkout)")
    pl.add_argument("--path", choices=["rebuild", "raise"], default="rebuild")
    pl.add_argument("--level", default="L2", help="for --path raise: the level to reach")
    pl.add_argument("--strategy", choices=["outside-in", "bottom-up"], help="default: proposed from the graph")
    pl.add_argument("--values", help="YAML mapping capability id -> business value 1 to 5 (owners' input)")
    pl.add_argument("--firm", type=int, default=5, help="packages fully specified; the rest is an outline")
    pl.add_argument("--prefix", default="")
    pl.add_argument("--overrides", help="YAML mapping repo -> domain")

    ev = sub.add_parser("eval", help="score the map prompt and model on the labelled eval set")
    ev.add_argument("--cases", default="evals/cases")
    ev.add_argument("--live", action="store_true")
    ev.add_argument("--confirmed-only", action="store_true", help="only cases a person has confirmed")
    ev.add_argument("--min-recall", type=float, default=0.0)
    ev.add_argument("--min-precision", type=float, default=0.0)

    fb = sub.add_parser("feedback", help="owners' corrections: lessons for the prompt, cases for the eval set")
    fb_sub = fb.add_subparsers(dest="action", required=True)
    fl = fb_sub.add_parser("lessons", help="the lessons a repo's map prompt would carry")
    fl.add_argument("--governance", required=True)
    fl.add_argument("--repo", required=True)
    fl.add_argument("--domain", help="default: from the repo name, as the catalog finds it")
    fx = fb_sub.add_parser("export-evals", help="write eval cases from corrections")
    fx.add_argument("--governance", required=True)
    fx.add_argument("--source", action="append", default=[], help="REPO=PATH of a local checkout (repeatable)")
    fx.add_argument("--out", default="evals/cases")

    est = sub.add_parser("estate", help="print what the estate graph covers")
    est.add_argument("--store", required=True)
    est.add_argument("--forget", metavar="REPO", help="take a retired repo out of the estate graph")

    cat = sub.add_parser("catalog", help="draft each domain's map entry and catalog from the estate graph")
    cat.add_argument("--store", required=True)
    cat.add_argument("--out", required=True, help="writes domains/<id>.yaml and catalogs/<id>.yaml here")
    cat.add_argument("--prefix", default="", help="enterprise prefix to strip from organization names")
    cat.add_argument("--overrides", help="YAML mapping repo -> domain")
    cat.add_argument("--existing", help="a directory with catalogs/<id>.yaml to keep owners' work from")
    cat.add_argument(
        "--domains-from-owners", action="store_true", help="use each directory's CODEOWNERS team as its domain"
    )
    cat.add_argument("--compose", action="store_true", help="propose capabilities that span components (live)")

    hand = sub.add_parser("handoff", help="print one domain's proposed catalog.yaml for owner review")
    hand.add_argument("domain")
    hand.add_argument("--store", required=True)
    hand.add_argument("--overrides", required=True, help="approved component-to-domain YAML assignments")
    source = hand.add_mutually_exclusive_group(required=True)
    source.add_argument("--current", help="the domain's current catalog.yaml")
    source.add_argument("--initial", action="store_true", help="this domain has no catalog yet")

    ready = sub.add_parser("ready", help="check whether a repo is ready for the tool to change it")
    ready.add_argument("repo")
    ready.add_argument("--store", required=True)
    ready.add_argument("--component", action="append", help="a touched component (repeatable; default: all)")
    ready.add_argument("--head", help="head commit of the default branch (read from the repo when omitted)")
    ready.add_argument("--catalog", help="the domain's catalog.yaml")
    ready.add_argument("--adapter", help="YAML describing the repo's deployment adapter")

    serve = sub.add_parser("serve", help="serve the jobs API")
    serve.add_argument("--store", help="a directory: FileStore (one pod)")
    serve.add_argument(
        "--database",
        default=os.environ.get("VALXEL_ESTATE_MAPPER_DATABASE_URL", ""),
        help="Postgres (default VALXEL_ESTATE_MAPPER_DATABASE_URL): any pod serves any workspace;"
        " implies --per-workspace",
    )
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--live", action="store_true")
    serve.add_argument(
        "--per-workspace",
        action="store_true",
        help="for the Valxel tool: --store is a root, with one store per workspace (X-Valxel-Workspace)",
    )

    mcp = sub.add_parser("mcp", help="serve the read-only MCP tools over stdio")
    mcp.add_argument("--store", required=True)
    mcp.add_argument("--programs", help="an estate-governance checkout, for the plan and package tools")

    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING)

    if args.command == "run":
        scope = []
        for r in args.repos:
            repo, _, rev = r.rpartition("@") if "@" in r and not r.startswith("git@") else (r, "", "")
            scope.append(RepoScope(repo=repo or r, commit=rev or "HEAD", paths=args.path))
        store = _store(args.store)
        runtime = []
        if args.runtime:
            runtime = [RuntimeFact.model_validate(x) for x in json.loads(Path(args.runtime).read_text())]
        job = new_job(scope, args.data_class)
        lessons = None
        if args.feedback:
            records = feedback.load(Path(args.feedback))
            over = _yaml(args.overrides)

            def lessons(repo: str) -> list[str]:
                return feedback.lessons_for(records, repo, catalog.domain_of(repo, args.prefix, over))

        reviewer = None
        if args.review:
            reviewer = GatewayReviewer(labels={"job": job.job_id}) if args.live else StubReviewer()
        runner = Runner(
            store,
            _client(args.live, {"job": job.job_id}),
            workers=args.workers,
            repo_workers=args.repo_workers,
            max_in_flight=args.max_in_flight,
            batch=args.batch,
            batch_min=args.batch_min,
            reviewer=reviewer,
            audit_rate=args.audit_rate,
            lessons=lessons,
        )
        runner.run(job, runtime)
        json.dump(_summary(store, job.job_id), sys.stdout, indent=1)
        print()
        return 0 if job.error is None else 1

    if args.command == "estate":
        store = _store(args.store)
        if args.forget and not Runner(store, StubClient()).forget(args.forget):
            print(f"{args.forget} is not in the estate", file=sys.stderr)
            return 1
        try:
            json.dump(queries.coverage(store), sys.stdout, indent=1)
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print()
        return 0

    if args.command == "handoff":
        import yaml

        try:
            assignments = yaml.safe_load(Path(args.overrides).read_text())
            if not isinstance(assignments, dict) or not assignments:
                raise ValueError("Expected approved component assignments")
            existing = {}
            if args.current:
                current = yaml.safe_load(Path(args.current).read_text())
                if not isinstance(current, dict) or current.get("domain") != args.domain:
                    raise ValueError("The current catalog must belong to the requested domain")
                existing[args.domain] = current
            store = _store(args.store)
            live = {f"{c.repo}/{c.component}" for c in queries.estate_graph(store).components}
            selected = {key for key, owner in assignments.items() if owner == args.domain}
            prior = {c["id"] for c in existing.get(args.domain, {}).get("components", [])}
            unknown = (selected - live - prior) | ((prior & live) - assignments.keys())
            if unknown or not (selected or prior) or args.domain == catalog.UNASSIGNED:
                refused = ", ".join(sorted(unknown)) or args.domain
                raise ValueError(f"Expected an explicit assignment for a known component: {refused}")
            # Do not fall back to the repo organization for unassigned components.
            scoped = {key: assignments.get(key, catalog.UNASSIGNED) for key in live}
            result = catalog.draft(store, overrides=scoped, existing=existing)
            doc = result["catalogs"][args.domain]
        except (OSError, yaml.YAMLError, queries.NotFound, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"Cannot draft handoff: {exc}", file=sys.stderr)
            return 1
        yaml.safe_dump(doc, sys.stdout, sort_keys=False, allow_unicode=True)
        return 0

    if args.command == "catalog":
        import yaml

        existing = {}
        if args.existing:
            for f in sorted((Path(args.existing) / "catalogs").glob("*.yaml")):
                existing[f.stem] = yaml.safe_load(f.read_text()) or {}
        overrides = yaml.safe_load(Path(args.overrides).read_text()) if args.overrides else None
        composites = None
        if args.compose:
            from .compose import GatewayComposer, compose_domains

            composites = compose_domains(
                queries.estate_graph(_store(args.store)),
                GatewayComposer(),
                args.prefix,
                overrides,
                args.domains_from_owners,
            )
        try:
            result = catalog.draft(
                _store(args.store),
                prefix=args.prefix,
                overrides=overrides,
                existing=existing,
                owners_as_domains=args.domains_from_owners,
                composites=composites,
            )
        except (queries.NotFound, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        out = Path(args.out)
        for kind in ("domains", "catalogs"):
            (out / kind).mkdir(parents=True, exist_ok=True)
            for d, doc in result[kind].items():
                (out / kind / f"{d}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
        json.dump({d: c["summary"] for d, c in result["catalogs"].items()}, sys.stdout, indent=1)
        print()
        return 0

    if args.command == "ready":
        import yaml

        cat_entries = None
        if args.catalog:
            doc = yaml.safe_load(Path(args.catalog).read_text()) or {}
            cat_entries = doc.get("components", []) if isinstance(doc, dict) else doc
        adapter = yaml.safe_load(Path(args.adapter).read_text()) if args.adapter else None
        try:
            report = readiness.readiness(
                _store(args.store),
                args.repo,
                components=args.component,
                head=args.head,
                catalog=cat_entries,
                adapter=adapter,
            )
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        json.dump(report, sys.stdout, indent=1)
        print()
        return 0 if report["ready"] else 3

    if args.command in ("manifest", "findings", "levels", "plan"):
        store = _store(args.store)
        try:
            if args.command == "manifest":
                result = queries.job_manifest(store, args.job)
            elif args.command == "findings":
                result = queries.findings(store)
            elif args.command == "levels":
                result = levels.level_report(store, args.domain, args.prefix, _yaml(args.overrides))
            else:
                drafted = planning.plan(
                    store,
                    args.domain,
                    args.program,
                    path=args.path,
                    level=args.level,
                    strategy=args.strategy,
                    values=_yaml(args.values),
                    prefix=args.prefix,
                    overrides=_yaml(args.overrides),
                    firm=args.firm,
                )
                root = planning.write_program(drafted, Path(args.out))
                result = {"written": str(root), "packages": [p["id"] for p in drafted["packages"]]}
        except queries.NotFound as exc:
            print(str(exc), file=sys.stderr)
            return 1
        json.dump(result, sys.stdout, indent=1, default=str)
        print()
        return 0

    if args.command == "eval":
        cases = evals.load_cases(Path(args.cases), args.confirmed_only)
        if not cases:
            print(f"no cases in {args.cases}", file=sys.stderr)
            return 1
        report = evals.run(_client(args.live, {"stage": "eval"}), cases)
        json.dump(report, sys.stdout, indent=1)
        print()
        short = evals.below(report, args.min_recall, args.min_precision)
        for line in short:
            print(f"below the gate: {line}", file=sys.stderr)
        return 4 if short else 0

    if args.command == "feedback":
        records = feedback.load(Path(args.governance))
        if args.action == "lessons":
            domain = args.domain or catalog.domain_of(args.repo)
            json.dump(feedback.lessons_for(records, args.repo, domain), sys.stdout, indent=1)
        else:
            sources = dict(s.split("=", 1) for s in args.source)
            written = feedback.export_evals(records, {k: Path(v) for k, v in sources.items()}, Path(args.out))
            json.dump([str(p) for p in written], sys.stdout, indent=1)
        print()
        return 0

    if args.command == "serve":
        import uvicorn

        from . import telemetry
        from .api import create_app

        telemetry.json_logs(logging.DEBUG if args.verbose else logging.INFO)
        telemetry.setup()

        if args.database:
            from .api import Workspaces
            from .store_pg import PostgresStore, open_pool, pod_id

            pool, owner = open_pool(args.database), pod_id()
            app = create_app(
                workspaces=Workspaces(
                    None,
                    lambda st: Runner(st, _client(args.live)),
                    make_store=lambda ws: PostgresStore(pool, ws, owner=owner),
                )
            )
        elif not args.store:
            print("serve needs --store or --database", file=sys.stderr)
            return 2
        elif args.per_workspace:
            from .api import Workspaces

            app = create_app(workspaces=Workspaces(Path(args.store), lambda st: Runner(st, _client(args.live))))
        else:
            if args.host not in {"127.0.0.1", "::1", "localhost"}:
                print("non-local serve requires --per-workspace or --database", file=sys.stderr)
                return 2
            store = _store(args.store)
            app = create_app(store, Runner(store, _client(args.live)))
        uvicorn.run(app, host=args.host, port=args.port, log_config=None)  # the JSON logs above
        return 0

    if args.command == "mcp":
        from .mcp_server import build_server

        build_server(_store(args.store), Path(args.programs) if args.programs else None).run()
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
