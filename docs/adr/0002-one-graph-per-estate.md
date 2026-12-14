# ADR 0002: One graph per estate, built from per-repo snapshots

Status: accepted

## Context

Large estates are mapped in batches: about 20 repos at a time, so that the first results arrive
early and the LLM gateway isn't flooded. Until now each job built its own graph from the repos in
that job, and the queries read the latest job's graph. With three batches that meant three
graphs. A call from a repo in batch 1 to a repo in batch 3 was unresolved in batch 1's graph, and
nothing ever resolved it; the queries could only see the last batch.

## Decision

- Each mapped repo keeps one snapshot: its component summaries at a commit, with the job that
  produced it. Mapping the repo again replaces the snapshot.
- The estate graph is the join of every repo's latest snapshot. It is rebuilt whenever a job
  finishes, a repo is forgotten or runtime facts arrive. The join runs in code with no model calls,
  so rebuilding it is cheap.
- All queries and MCP tools read the estate graph. Jobs no longer have graphs.
- Coverage separates unresolved calls inside the estate (a later batch may resolve them) from
  third-party hosts.
- Runtime facts are kept for the estate and applied only between components that have been
  mapped.
- Repos are named owner/name when cloned, so repos with the same name in different domain
  organizations stay apart. A second repo with a name already in the estate is refused until the
  first is forgotten, rather than silently replacing it.
- The repos in a job run in parallel, and model calls share one cap across repos and jobs.

## Consequences

- Batching only decides when work runs, not which repos can be linked.
- Adding a repo, or a whole domain, later is the same operation as the first batch.
- The latest mapping of each repo wins, even if it ran an older commit; pin commits when that
  matters.
- One instance holds the estate in its store. Several instances need the Postgres store and a
  shared job queue, so they agree on snapshots and rebuild the graph under one lock.
