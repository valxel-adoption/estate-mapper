"""Read-only MCP tools, so agents in the Valxel SDLC tool can ask what an estate already does before
they design a change. The tools only read: starting jobs goes through the jobs API, which the tool
calls on a person's or a pipeline's behalf."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import levels, planning, queries, readiness
from .store import Store


def capabilities(store: Store, target: str) -> dict[str, Any]:
    """A component's capabilities, or a domain's (components whose domain is `target`)."""
    from .catalog import domain_for

    graph = queries.estate_graph(store)
    out = []
    for c in graph.components:
        ident = f"{c.repo}/{c.component}"
        if target in (ident, c.component, domain_for(c)):
            out += [
                {
                    "id": k.id,
                    "name": k.name,
                    "description": k.description,
                    "uses": k.uses,
                    "source": k.source,
                    "evidence": [f"{e.path}:{e.line}" for e in k.evidence[:3]],
                }
                for k in c.capabilities
            ]
    if not out:
        raise queries.NotFound(f"no capabilities recorded for {target}")
    return {"target": target, "capabilities": out}


def build_server(store: Store, programs: Path | None = None) -> Any:
    from mcp.server.mcpserver import MCPServer  # optional dependency: pip install valxel-estate-mapper[service]
    from mcp.types import ToolAnnotations

    mcp = MCPServer(
        "valxel-estate-mapper",
        instructions="Read-only questions about a mapped estate. Answers come from one graph across every "
        "mapped repo; estate_coverage says which repos are in it and which calls it cannot place yet.",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    def answer(fn: Any, *args: Any) -> str:
        try:
            return json.dumps(fn(store, *args), indent=1)
        except queries.NotFound as exc:
            return json.dumps({"error": str(exc)})

    @mcp.tool(annotations=read_only)
    def find_capability(query: str) -> str:
        """Find components that already do something: matches routes, gRPC services, topics, tables,
        domain terms and recorded responsibilities. Every match carries file and line evidence."""
        return answer(queries.find_capability, query)

    @mcp.tool(annotations=read_only)
    def consumers_of(target: str) -> str:
        """Who calls a component, gRPC service, route ("GET /cart") or topic, with evidence and
        whether each call was seen at runtime."""
        return answer(queries.consumers_of, target)

    @mcp.tool(annotations=read_only)
    def impact_of_change(target: str, depth: int = 2) -> str:
        """Who is affected if a component or the contract it provides changes: consumers by level,
        up to `depth`, and components sharing its tables."""
        return answer(queries.impact_of_change, target, max(1, min(depth, 5)))

    @mcp.tool(annotations=read_only)
    def estate_coverage() -> str:
        """Which repos the estate graph covers, at which commits, and the calls it cannot place yet:
        internal ones (a repo not mapped yet, or code Estate Mapper cannot read) and third-party hosts.
        Check it before trusting that a capability or a consumer does not exist."""
        return answer(queries.coverage)

    @mcp.tool(annotations=read_only)
    def external_systems(target: str = "") -> str:
        """Systems outside the estate (third-party APIs, databases, queue managers, mail, file and
        directory servers, app servers, vendor SDKs) and who uses them, with evidence. With a
        component, its external dependencies; with a system ("api.stripe.com"), its users."""
        return answer(queries.external_systems, target or None)

    @mcp.tool(annotations=read_only)
    def readiness_check(repo: str, components: list[str] | None = None) -> str:
        """Whether a legacy repo is ready for the tool to change it: mapped at its head, edges seen
        at runtime, tests and declared contracts in place. The catalog and deployment-adapter checks
        need inputs the jobs API takes, so here they report needs_input. Failed checks come with
        the task that fixes them."""
        return answer(lambda st, r: readiness.readiness(st, r, components=components), repo)

    @mcp.tool(annotations=read_only)
    def repo_status(repo: str) -> str:
        """Whether a repo has been mapped (conformance level L0), at which commit, and how many
        units still need a person's review."""
        return answer(queries.repo_status, repo)

    @mcp.tool(annotations=read_only)
    def list_capabilities(target: str) -> str:
        """What a component or a domain does, in business terms: its capabilities, what realises each
        (routes, topics, tables) and the evidence. `source: routes` marks a placeholder from an
        offline run, not a confirmed capability."""
        return answer(capabilities, target)

    @mcp.tool(annotations=read_only)
    def level_report(domain: str = "") -> str:
        """Which conformance levels (L0 to L3, and a rebuild) each domain's mapped record supports,
        what the record still lacks for each, and the controls a level needs that the code doesn't
        have yet. A domain's level is its lowest component's."""
        return answer(lambda st: levels.level_report(st, domain or None))

    def program(fn: Any, *args: Any) -> str:
        if programs is None:
            return json.dumps({"error": "this server was started without --programs"})
        try:
            return json.dumps(fn(programs, *args), indent=1, default=str)
        except queries.NotFound as exc:
            return json.dumps({"error": str(exc)})

    @mcp.tool(annotations=read_only)
    def plan(program_id: str) -> str:
        """A program's approved plan: its strategy, packages in order, scores and status."""
        return program(lambda root, p: planning.load_program(root, p)["plan"], program_id)

    @mcp.tool(annotations=read_only)
    def next_packages(program_id: str, domain: str = "") -> str:
        """Packages released to the tool whose dependencies are done: what can start now."""
        return program(planning.next_packages, program_id, domain or None)

    @mcp.tool(annotations=read_only)
    def package(program_id: str, package_id: str) -> str:
        """One work package in full: scope, contracts to keep and their consumers, test doubles,
        readiness checks, acceptance and rollout, with scores and the signals behind them."""

        def one(root: Path, p: str, k: str) -> Any:
            pkgs = planning.load_program(root, p)["packages"]
            if k not in pkgs:
                raise queries.NotFound(f"no package {k} in {p}")
            return pkgs[k]

        return program(one, program_id, package_id)

    return mcp
