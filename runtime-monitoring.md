# Monitoring runtime evidence and mapping attempts

Deploy the Mapper reader before enabling version 2 pushes from observability-mcp. Back up legacy graphs before rolling back a writer. Old versions do not preserve the new watermarks on rejoin.

POST /v1/estate/runtime accepts the legacy array and a version 2 object with domain and sources. Each source carries source type, observation end, fetch time, window, completeness and facts. The bearer token and X-Valxel-Workspace resolve the store. Use one publisher per workspace, domain and source type. Empty complete snapshots supersede the previous set. Partial reads retain the prior facts for diagnosis but cannot confirm them. Older snapshots return 409. Exact replays cannot renew freshness. A graph that has received versioned evidence uses only that evidence for confirmation. Legacy arrays still populate historical storage and undated evidence alone cannot satisfy readiness.

VALXEL_RUNTIME_MAX_AGE_S defaults to 108000 seconds (30 hours for nightly sources). Set it to the expected cadence plus tolerated delay. The authenticated GET /v1/estate/health returns separate push and observation timestamps, last complete observation, source state, job progress, review backlog and token usage. Input and output totals reflect recorded model responses. They are not an invoice.

Run the following example every five minutes from an independent scheduler with network access to Mapper. Inject VALXEL_ESTATE_MAPPER_API_KEY from a secret and VALXEL_WORKSPACE for multi-workspace installs. Adjust all thresholds and prices for the actual workload. Repeat --expect for every required source, including feeds that have never arrived.

    python -m valxel_estate_mapper.monitor https://mapper.example.org --expect shop/jaeger --expect shop/service_graph --stage-seconds 3600 --token-limit 2000000 --cost 3 15 30

The optional cost arguments are USD per million input tokens, USD per million output tokens and a per-job limit in USD. Use a blended rate for mixed models. A job stage is the parent job stage, which can encompass parallel repo work. Inspect silent_seconds to distinguish progress from a stall. The monitor considers active jobs and jobs updated in the last hour by default. Set --recent-seconds longer than the polling interval.

Route exit 1 to the operator with the JSON alert details and exit 2 to monitoring availability. Deduplicate by workspace, source or job, and reason. Resolve on exit 0. Watch the scheduler independently. Test with a missing source, paused pushes beyond expiry, and a denied connection. The repository does not provision credentials or change a running scheduler.
