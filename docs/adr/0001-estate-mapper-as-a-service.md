# ADR 0001: Estate Mapper runs as its own service

Status: accepted, 2026-12-09

## Context

Estate Mapper is Phase 1 of bringing existing estates into the Valxel agentic SDLC. It was first planned
as a package inside `valxel-platform/agentic-sdlc`. Three things changed that:

- The tool is being hardened, and Estate Mapper's batch path, overview phase and evals would have edited
  the same files (the model gateway, waits, the watcher, the critic and the eval store).
- The target-state architecture adds more brownfield pieces after Estate Mapper: a capability registry,
  a program orchestrator and domain agents. They belong together, apart from the tool's core.
- The tool reaches Estate Mapper in three different shapes:

| Scenario | Shape |
| --- | --- |
| Initial adoption of a value stream or estate, in batches of about 20 repos | Long-running job, hours |
| Adoption gate: owners review conflicts and claims | Read results, write decisions |
| Refresh after every merge to a default branch | Event-driven, small and frequent |
| Nightly runtime reconciliation | Scheduled job |
| Agents asking what exists, who consumes it, what a change affects | Interactive queries, low latency |
| Conformance level L0 ("indexed and mapped") | Status lookup |
| Map and reduce eval replays | Batch job |

## Decision

Estate Mapper is a service in the `valxel-adoption` organization:

- a **jobs API** for long-running work, which the tool waits on through an `estate-mapper` wait kind, the
  same way it waits on CI and deploys;
- **read-only MCP tools** for agents' questions;
- its own subscription to source-control webhooks for refreshes after a merge (next release);
- model calls through `ss-llm-gateway`, like every other Valxel component, so data-class rules,
  budgets, audit and the usage ledger apply unchanged. The batch API belongs in the gateway, not in
  the tool.

## Consequences

- Estate Mapper deploys and versions on its own, and the tool gains only a thin client and a wait kind.
- Hours-long jobs never run inside the tool's process.
- The tool's Phase 1 integration (the overview document phase, the adoption gate in the console,
  the evals in the config gate) waits until its hardening is done; Estate Mapper's own pipeline does not.
- Two deployables instead of one for a customer's platform team; both install with the same Helm
  and Terraform packaging.
