# Valxel Estate Mapper

Estate Mapper reads an existing estate's repositories and runtime, and records what each part does, with
evidence for every claim. It is the first step of bringing a brownfield codebase into the Valxel
agentic SDLC: repos it has mapped are at conformance level L0, and everything later (domains,
the capability registry, cross-domain programs) builds on its record.

It runs as its own service. The Valxel SDLC tool starts jobs through the jobs API and waits on them
like it waits on CI; its agents ask questions through the MCP tools. See
[ADR 0001](docs/adr/0001-estate-mapper-as-a-service.md).

## What a job does

| Stage | What happens | Model calls |
| --- | --- | --- |
| Discover | Inventory each repo at a commit: languages, build tools, CI, deploy targets, owners (CODEOWNERS, else commit authors by name), and components (Dockerfiles, Helm charts) | None |
| Plan (C1) | Group source files into units by directory and a token budget; a cache key per unit from its blob hashes and the schema, prompt and parser versions | None |
| Parse (C1) | Deterministic facts per file with tree-sitter and framework rules (table below), plus declared contracts: `.proto` services, OpenAPI paths, SQL migrations | None |
| Map (C2) | One request per unit for a `UnitExtract`: responsibilities, endpoints, outbound calls, domain terms, config keys, decisions, risks, each with `path:line` evidence and a quote | One per unit, through the LLM gateway |
| Validate (C3) | Schema; every quote must be within three lines of where it says; every route the parser found must be listed and every route listed must be in the code. Failures are retried with the errors, twice; then the unit is `needs_review` | Retries only |
| Reduce and join (C4) | Units roll up into components; calls are matched to the component that serves them (gRPC by implemented service, HTTP by host or route template, topics producer to consumer); shared tables are flagged; runtime facts mark each edge confirmed, code-only or runtime-only | None |

A re-run skips every unit whose code hasn't changed. Units left at `needs_review` are retried.

### One graph per estate

A job doesn't build a graph of its own. Each repo it maps replaces that repo's snapshot, and
the estate graph is rebuilt from the latest snapshot of every repo mapped so far. So an estate
can be mapped in batches (20 repos this week, 20 next week) and still end up with one graph: a
call from batch 1 into a repo in batch 3 stays unresolved until batch 3 finishes, then resolves
with no new model calls. `GET /v1/estate/coverage` shows which repos are in and which calls are
still waiting. See [ADR 0002](docs/adr/0002-one-graph-per-estate.md).

The repos in a job run in parallel (three at a time by default), and every model call from every
repo and job takes a slot from one shared cap (16 by default), so the LLM gateway sees a steady load
however the estate is batched. A repo that fails doesn't stop the others; the job ends `failed`
and names it.

Repos are named by owner and name when cloned (`acme-payments/api`), so two domains' `api` repos
stay apart. Mapping a different repo under a name the estate already has is refused until the
old one is forgotten.

### Languages and frameworks

| Language | Found deterministically |
| --- | --- |
| Java | Spring MVC and WebFlux, JAX-RS, Spring Data and JPA entities, Kafka and JMS listeners, `KafkaTemplate`, Feign, RestTemplate and WebClient, gRPC servers and stubs, `@Value` keys |
| TypeScript and JavaScript | Express, Fastify and Koa routers, NestJS controllers, axios, fetch, Angular `HttpClient`, gRPC services and clients, kafkajs, `process.env` |
| Python | FastAPI, Flask and Django routes, SQLAlchemy and Django models, requests, httpx and aiohttp, gRPC servicers and stubs, Kafka, Celery tasks, `os.environ` |
| Go | net/http, gorilla/mux, gin, echo and chi routes, gRPC servers and clients, net/http clients, `database/sql` and GORM tables, Kafka writers and readers, `os.Getenv` |
| C# and .NET | ASP.NET Core and Web API controller routes, minimal APIs and route groups, `HttpClient` calls (URLs followed through local variables and fields), gRPC services and clients, WCF service contracts, generated proxies and `ChannelFactory`, Entity Framework tables, raw SQL and stored procedures through ADO.NET, EF Core and Dapper, Kafka, RabbitMQ and Azure Service Bus, `IConfiguration` keys; projects, roles and references from `.csproj`; `appsettings*.json` and `web.config`/`app.config` connection strings, settings and WCF client endpoints |
| PL/SQL and T-SQL | Packages, procedures, functions, triggers and views a schema defines; the procedures it calls (`pkg.proc(...)`, `EXEC`); tables it reads and writes; database links and linked servers; `UTL_HTTP` and APEX web service calls, `UTL_SMTP`, `UTL_FILE`, Oracle Advanced Queuing |
| All | `.proto` services and methods, OpenAPI paths, `CREATE TABLE` in SQL migrations |

Calls into stored procedures from Java (`prepareCall`, `SimpleJdbcCall`, `@Procedure`,
`@NamedStoredProcedureQuery`) and from C# join to the component whose SQL defines the procedure, as
`procedure` edges.

Other languages (Kotlin, Ruby, COBOL, ...) are inventoried but not yet parsed or mapped. Each job
counts their files by extension as `unread code` in `counts.files`; a call to a service written in
one shows up as an unresolved call, not a wrong edge.

### J2EE, SOA and config

| What | Providers from | Callers from |
| --- | --- | --- |
| EJB | `@Stateless`/`@Stateful`/`@Singleton`/`@MessageDriven`, EJB 2.x bean classes, `ejb-jar.xml`, WebLogic and JBoss descriptors (JNDI names) | `@EJB`, `ejb-ref`/`ejb-local-ref`, JNDI lookups |
| SOAP | `@WebService`, `sun-jaxws.xml`, CXF `jaxws:endpoint`, Camel `cxf:` consumers | generated stubs (`getXPort()`, `@WebServiceClient`), `@WebServiceRef`, `Service.create`, `BindingProvider` addresses, Spring-WS, CXF `jaxws:client`, `JaxWsPortProxyFactoryBean`, Axis locators, Mule `ws:consumer-config` |
| Queues | MDB destinations, `@JmsListener`, `@RabbitListener`, listener containers, Camel and Mule consumers | `JmsTemplate`, `@Resource` queues, `createQueue`, IBM MQ `accessQueue`, Rabbit templates, Camel and Mule producers |
| HTTP | servlet mappings (`web.xml`), Camel and Mule listeners | RMI, HTTP invoker and Hessian proxies; URLs built from `@Value("${key}")` fields resolve through config |

Config and descriptors name the systems a component connects to: Spring `application`/`bootstrap`
YAML and properties (by profile; dev, local and test profiles skipped), other `.properties`, `.env`
templates, Helm values, Kubernetes ConfigMaps and container env, `web.xml` env entries, Spring XML
bean properties, Tomcat `server.xml`/`context.xml`, JBoss datasources, WebLogic JDBC modules, and
WSDL addresses. Each value is reduced to scheme, host, port and database or service name;
credentials, query strings and options are never stored, and evidence quotes the key, not the
value. Secret files, test resources and build-tool wrappers aren't read.

### Monorepos

A repo can hold many components: the modules of a Maven or Gradle build, npm, pnpm or yarn
workspace packages, Nx projects, Bazel binaries, and anything with a Dockerfile or chart. Each gets
a role (service, frontend, library or test) and owners from the CODEOWNERS rules for its directory.
Libraries are linked to the modules that build them in (`module` edges, by Maven coordinates, Gradle
project paths, package names, Go module paths, Python project names or Bazel labels, across the
whole estate), so a change to a shared library shows its impact.

A large repo can be mapped in batches: give a job `paths` (`services/payments/**`) and only those
components are mapped; the rest keep what earlier runs found, and coverage lists what's left.
Freshness is per component: readiness compares the component's directory, not the repo's commit.

Frontend calls are followed to their backend: base URLs from Angular environments and public
bundler variables (`VITE_`, `REACT_APP_`, `NEXT_PUBLIC_`, ...), the frontend's dev proxy or nginx
rewrites, backend context paths, and Spring Cloud Gateway, Zuul, Ingress and Route prefixes.
Gateways and proxies get edges to the services they forward to. See
[ADR 0004](docs/adr/0004-monorepos.md).

### External systems and exposure

Whatever a component reaches outside the estate becomes a node, `external:<kind>:<label>`, with
evidence: third-party HTTP and SOAP hosts, databases (`oracle@db01.corp/ledger`), brokers and
queue managers, mail, file and directory servers, app servers (`t3://`, `iiop://`, RMI), and vendor
SDKs found from imports (AWS, GCP, Azure, Stripe, Braintree, PayPal, Adyen, Twilio, SendGrid,
Salesforce, IBM MQ, TIBCO EMS, CICS, IBM i, mail, SFTP, LDAP). Ingress, OpenShift Routes, Helm
ingress values, EAR context roots and runtime entry points record which components are reached
from outside. Runtime facts confirm external edges too. See
[ADR 0003](docs/adr/0003-legacy-estates-and-external-systems.md).

## Catalog drafts and the readiness check

The estate graph records what the code does. The domain catalog adds what people decide, and
Estate Mapper drafts it for them:

- **Domain map** (`domains/<id>.yaml`, for `estate-governance`): each domain's repos at their
  commits, its components, and the domains it depends on or serves. Domains come from the
  organization a repo sits in (`--prefix acme-` turns `acme-payments` into `payments`); an
  overrides file places repos that don't follow that layout.
- **Domain catalog** (`catalogs/<id>.yaml`, for the domain's `governance` repo): one entry per
  component, with its owners, responsibilities, the interfaces it provides (HTTP, gRPC, EJB, SOAP,
  topics; declared in a contract or not; public, internal or with no known consumer), what it
  consumes, its tables, its external dependencies (each with a `test_double` for owners to set),
  and how it is exposed. Summary,
  data class and SLO are left for the owners. Entries start as `draft`.

A redraft (`--existing`) keeps everything owners wrote. An approved entry stays approved while its
interfaces, calls, tables and observed rule texts are unchanged; when they change it becomes `changed`, listing the
differences, until an owner approves it again. Components gone from the graph become `removed`.

### Hand off one domain to its owner

Use the approved component assignments from the estate, for example
`{"acme-orders/api/orders": "sales"}` in `owners.yaml`. Each key must identify a component.
The handoff reads the local snapshot store and prints one proposed catalog. Use a separate
output file so the current catalog stays intact if the command fails.

```sh
valxel-estate-mapper handoff sales --store .estate-mapper --overrides owners.yaml \
  --initial > sales-proposal.yaml
# On later runs, start from the owner's merged copy.
valxel-estate-mapper handoff sales --store .estate-mapper --overrides owners.yaml \
  --current ../sales-governance/catalog.yaml > sales-proposal.yaml
```

Review the proposal in the domain's governance repo as a change to `catalog.yaml`. The merged
file is readable without Mapper. It includes rule text, the component revision and source locations.
Mapper labels its inferences `observed`. Their evidence refers to the component's `commit`,
which can differ from the repository revision on a partial remap. Accepting a catalog
does not approve a business rule.

Edit `rules` to correct the catalog. Leave `rule_base` alone. It holds the last mapped texts
for comparison. A redraft updates untouched rules and marks approved entries `changed` when
mapped text changes. Moving a source line or changing a commit alone does not require review.
Mapper compares each rule separately. Owner corrections and additions get `origin: owner`
without Mapper's citations. Deleting a rule keeps that observation out of `rules` and puts it
under `observed_rules` while it is still seen. Newly observed text enters `rules` independently.

Linking tests does not change authorship. When a linked observation disappears or is reworded,
`previously_observed` preserves its last citation, commit and test links as history. Review the
new wording before linking tests to it. For legacy catalogs without a baseline, matching rules
get current citations. Unmatched rows keep their original evidence and appear by text in
`unattributed_rules` so subsequent drafts do not infer ownership.

When a component disappears, pass its previous catalog to propose removal, even for the last
component in a domain. An estate redraft with both assignments and the previous catalog warns
both domains about transfers. The old domain keeps its corrections for review. They are never
copied into another domain automatically.

Keep the complete file in Git. For limited prompt space, select relevant records from `rules`
and `observed_rules` with their evidence and component revision. Exclude `rule_base` from
prompts. It is comparison metadata and can repeat text.

For a rule, the owner can add `tests: [src/test/java/OrderLimitTest.java]` using paths relative
to the source repo. The next draft's `rule_test_checks` lists each file as `present` or `missing`
among regular files tracked anywhere in the repo at the inventory commit, including sibling
components and feature files. Older snapshots report `unknown` until
remapped. A path check neither runs the test nor proves it covers the rule. Route usage alone
never creates a test link.

Before the tool takes a feature that changes a legacy repo, it asks for a readiness report.
Each check passes, warns, fails or needs input, and a failed check names the task that fixes it,
which becomes the feature's first task:

| Check | Passes when |
| --- | --- |
| `mapped_and_fresh` | The repo's snapshot is at the head of its default branch |
| `catalogued` | Every touched component has an approved catalog entry (the caller passes the catalog) |
| `edges_seen_at_runtime` | Runtime facts cover every edge of the touched components; runtime-only and code-only edges are listed |
| `safety_net` | Each touched component has tests, and every interface others use has an OpenAPI or .proto contract |
| `deployment_adapter` | An adapter is registered (the caller passes it); missing capabilities list the fallback the tool uses |
| `external_systems` | Every external system a touched component reaches has a `test_double` (sandbox, stub or contract) in the catalog; external exposure is listed |

Runtime facts can name services the way observability does (`cartservice`); Estate Mapper maps each
name to a component, exactly or by suffix, and holds back facts it can't place until it can.

## From record to plan

A mapped record is meant to support every conformance level, from L0 (the domain stays as it is,
published over MCP) to a rebuild, so the owner can pick the level per domain and change it later
without mapping again.

| Stage | What it adds | Where |
| --- | --- | --- |
| Map | Capabilities per unit; business rules (`decisions`) and risks, each quoted | `extract.py` (prompt version 2) |
| Summarize | Capabilities merged per component; endpoint purposes, rules, risks, schedules, flag and telemetry SDKs, routes its tests call | `reduce.py` |
| Parsers | Who may call each route (Spring Security, Jakarta, ASP.NET Core); scheduled work (`@Scheduled`, EJB timers, Quartz, Hangfire, hosted services, `DBMS_SCHEDULER`, CronJobs, crontabs); read or write per table from SQL | `parsers/` |
| Join | `table_access`: per table, which components read it, write it, or both | `reduce.py` |
| Catalog | Each entry carries its capabilities (owners approve them; edits survive redrafts), rules, risks, schedules and delivery facts; `--compose` adds capabilities that span components, one model call per domain | `catalog.py`, `compose.py` |
| Level report | For each component and domain, which levels the record supports, what it lacks, and the controls each level needs | `levels.py` |
| Planner | Capabilities scored (criticality, risk, effort, owners' value; churn from git) and ordered outside-in or bottom-up, as work packages under `programs/<id>/` for a pull request to estate-governance (G1-P); or, to raise a domain in place, the level report's missing controls | `planning.py` |

## Quality of mapped claims

| Check | What it catches | Runs |
| --- | --- | --- |
| Validation | Invented files, lines, quotes and routes | Every unit (`validate.py`) |
| Eval set | Accuracy per prompt and model version (`evals/`) | `valxel-estate-mapper eval`, when the prompt or model changes |
| Claim reviewer | A real quote that doesn't support its claim | `--review`: rules always, every claim for sensitive data classes (`review.py`) |
| Sampling audit | Drift: a new framework, a model update | `--audit-rate`: agreement rate in the job's counts |
| Parser findings | What the model found that no parser did; traffic with no code edge | `valxel-estate-mapper findings` |
| Run invariants and file coverage | A file in two units, a unit over budget; every file mapped or skipped with a reason | Every run, in the job's counts |
| Golden estates | Graph changes on four reference estates at pinned commits | `scripts/golden.py`, in CI on parser changes and weekly |

Owners' corrections live in `feedback/<domain>.yaml` in their governance repo. Approved ones become
lessons in the map prompt for their scope (`--feedback`), re-mapping only the units they cover, and
eval cases (`valxel-estate-mapper feedback export-evals`). See `feedback.py`.

## Running it

```sh
pip install -e ".[service,live]"

# Offline: parser facts only, no model. Useful for a first look and for estates whose data class
# may not reach a model.
valxel-estate-mapper run ../microservices-demo --store .estate-mapper

# Through the LLM gateway (ss-llm-gateway), which holds provider keys and applies data-class rules.
export VALXEL_LLM_GATEWAY_URL=https://llm-gateway.internal VALXEL_LLM_GATEWAY_API_KEY=...
valxel-estate-mapper run https://github.com/acme/orders@v2.3.0 --live --store .estate-mapper

# Part of a monorepo: only these components are mapped; the rest keep earlier results
valxel-estate-mapper run https://github.com/acme/platform --live --store .estate-mapper --path 'services/payments/**' --path web

# What the estate graph covers so far, and taking a retired repo out
valxel-estate-mapper estate --store .estate-mapper
valxel-estate-mapper estate --store .estate-mapper --forget acme/old-billing

# Draft domain maps and catalogs; check a repo before feature work
valxel-estate-mapper catalog --store .estate-mapper --out drafts --prefix acme- --existing governance-checkouts
valxel-estate-mapper catalog --store .estate-mapper --out drafts --domains-from-owners   # a monorepo: domains by CODEOWNERS team
valxel-estate-mapper ready acme-orders/api --store .estate-mapper --catalog catalog.yaml --adapter adapter.yaml

# Batches through the gateway (half price), with the claim reviewer and a 5% audit
valxel-estate-mapper run https://github.com/acme/orders --live --batch --review --audit-rate 0.05 --store .estate-mapper

# What a job covered, parser gaps, levels, and a plan
valxel-estate-mapper manifest JOB_ID --store .estate-mapper
valxel-estate-mapper findings --store .estate-mapper
valxel-estate-mapper levels --store .estate-mapper --domain payments
valxel-estate-mapper plan --store .estate-mapper --domain payments --program pay-2027 --out ../estate-governance
valxel-estate-mapper plan --store .estate-mapper --domain claims --program claims-l2 --path raise --level L2 --out ../estate-governance

# The eval set, and owners' corrections
valxel-estate-mapper eval --live --confirmed-only --min-recall 0.8 --min-precision 0.8
valxel-estate-mapper feedback export-evals --governance ../payments-governance --source acme/ledger=../ledger

# Standalone single-estate loopback only
export VALXEL_ESTATE_MAPPER_API_KEY=... VALXEL_ESTATE_MAPPER_REPO_ROOT=/srv/repos
valxel-estate-mapper serve --store /var/lib/estate-mapper --live
# Shared serving requires signed credentials and live grants (below)
export VALXEL_ESTATE_MAPPER_ISSUER=https://issuer.example VALXEL_ESTATE_MAPPER_ENVIRONMENT=prod
export VALXEL_ESTATE_MAPPER_PUBLIC_KEY_FILE=/run/mapper/issuer.pem
# Only for the local per-workspace file store
export VALXEL_ESTATE_MAPPER_GRANTS_FILE=/run/mapper/grants.json
valxel-estate-mapper serve --store /var/lib/estate-mapper --live --per-workspace
# In the tool's cluster: the store in Postgres, so any pod serves any workspace
export VALXEL_ESTATE_MAPPER_TOOL_CLIENT_ID=tool
VALXEL_ESTATE_MAPPER_DATABASE_URL=postgresql://... valxel-estate-mapper serve --live
valxel-estate-mapper mcp --store /var/lib/estate-mapper --programs /srv/estate-governance
```

On Google's Online Boutique, an offline run finds all 16 frontend routes, all 11 gRPC services and
the call graph between them in well under a second.

## Jobs API

Only `/healthz` is public among the service operations. Standalone loopback serving retains the
local API key. In per-workspace and Postgres modes there is **no static-key fallback**. Provision
the issuer's RSA public key (PEM, at least 2048 bits) on every
replica. Serve and test the new clients and configuration together before switching traffic.
Drain old pods and revoke the legacy key. Rotate the pinned key with a coordinated restart.

Use a signed RS256 bearer token with exact `iss`, single `aud` of
`urn:valxel:estate-mapper:<environment>`, integer `iat` and `exp` at most 300 seconds apart,
`workspace`, `sub`, `client_id`, `grant_id` and space-separated `scope`. A supplied
`X-Valxel-Workspace` must agree with the token. Optional `job_id` limits a credential to that
job's routes. For the scheduled monitor, project a fresh estate.read token into
`VALXEL_ESTATE_MAPPER_TOKEN_FILE` before each run. Give the runtime publisher only `runtime.publish` and a separate grant.

### Shared grants in PostgreSQL

In database mode every check reads the workspace's row in `mapper_grants` under forced row-level
security. No mounted grants file is required or consulted. A database failure denies access.
Only the configured tool client can administer grants, using a dedicated signed token with
`scope=grants.manage`, signed workspace and the exact path grant ID. The issuer must restrict
that scope to approved operations. This bootstrap credential needs no existing grant and cannot
call data routes. No grant can confer management rights. Use HTTPS and restrict ingress to the tool.

- `PUT /v1/grants/{grant_id}` accepts the inner object below **without workspace**. Supply the
  grantee client, subject, expiry (Unix seconds), allowed scopes and approved repositories.
  Identical retries return 204. For changes, withdraw the old grant and use a new ID (conflict 409).
- `DELETE /v1/grants/{grant_id}` returns 204 and leaves a permanent tombstone in that workspace,
  even when delivered ahead of PUT. Issuance and withdrawal retain caller and time in the row.
  No tool database access is required. Confirm the withdrawal succeeded before relying on it.

JWT validation tolerates 30 seconds of clock skew including up to 30 seconds after token expiry.
Grant expiry and withdrawal have no grace period. Deploy with database schema permissions for
the existing store initializer. Drain file-backed instances and issue fresh approved grants before
cutover. Do not restore withdrawn permissions by switching back to a stale projection.

### Local per-workspace file store only

Example read-only grant projection for the standalone file store:

```json
{
  "approval-17": {
    "workspace": "acme", "client_id": "tool", "sub": "worker-7",
    "expires": 1893456000,
    "scopes": ["jobs.start", "jobs.read", "estate.read"],
    "repos": ["https://github.com/acme/orders.git"]
  }
}
```

The grant limits job starts to exact approved repository strings. Reads cover the workspace
unless bound to a job. Submission with runtime facts additionally requires `runtime.publish`.
Deletion requires `estate.delete` and the snapshot source in the approved repos (ignore the Git URL suffix `.git`).
Never reuse revoked grant IDs. Token expiry limits new requests. Accepted background jobs use the separately
expiring grant, checked at dispatch, repository work, model batches, retries and publication.
Withdrawal stops subsequent work at the next check after database commit or local file update. Already dispatched
calls and previously retained maps are separate concerns. A missing grant source denies access.
The operator must verify withdrawal across pods, key rotation and client cutover before rollout.

In the tool's cluster the store is Postgres (`VALXEL_ESTATE_MAPPER_DATABASE_URL`, `store_pg.py`), so
Estate Mapper is stateless and the tool runs as many pods as it has mappings (none when idle):

- **Workspaces apart:** every record carries its workspace, and row-level security (forced, so the
  table's owner is bound too) shows a transaction only the workspace it names. The login must not be
  a superuser or bypass row-level security; Estate Mapper refuses to start if it is.
- **Locks across pods:** a repo's snapshot and a workspace's estate graph are written under Postgres
  advisory locks, so two pods mapping the same estate take turns.
- **A pod that stops:** the pod running a job holds a lease on it, renewed while it runs. A job whose
  lease ran out is failed as interrupted when it's next read; the tool retries it with a fresh token
  (tokens are never stored), and every extract finished before is reused.

The Valxel tool starts and approves mappings (ADR 0016 in agentic-sdlc): a person approves which
repos are read, the tool mints a read-only token per org for the job, and the tool writes the
drafts it gets back to Git. Estate Mapper itself writes nothing to GitHub when the tool drives it.

| Route | Does |
| --- | --- |
| `POST /v1/jobs` | Start a job: `{"scope": [{"repo": "<path or https URL>", "commit": "HEAD"}], "data_class": "general", "runtime": [...], "credentials": {"github.com/<org>": "<read-only token>"}}`. Returns 202 with the job. Credentials go to git through its environment, only to clone, and are never stored, logged or returned |
| `GET /v1/jobs/{id}` | The job's stage (`queued`, `discover`, `reduce`, `done`, `failed`), each repo's own stage (`discover`, `plan`, `map`, `reduce`, `done`, `failed`), and counts: units, cached, mapped, valid, needs review, model calls, tokens |
| `GET /v1/jobs/{id}/inventory` | What Discover found per repo |
| `GET /v1/jobs/{id}/extracts?status=needs_review` | Extracts, with their facts and validation errors; the adoption gate shows `needs_review` first |
| `GET /v1/jobs/{id}/manifest` | Every unit: files, size, cache key, status, attempts, model, batch and round, reviewer rejections, parser findings |
| `GET /v1/estate/findings` | Parser gaps: what the model found that parsers missed, and runtime-only edges |
| `GET /v1/estate/levels?domain=` | The level report |
| `GET /v1/estate/graph` | The estate graph: components, edges with evidence and runtime status, shared tables, unresolved calls |
| `GET /v1/estate/coverage` | Repos in the graph and their commits; unresolved calls inside the estate (waiting on a repo not mapped yet, or code Estate Mapper can't read) and third-party hosts |
| `POST /v1/estate/runtime` | Add runtime facts and rejoin; facts about components not mapped yet are kept until they are |
| `DELETE /v1/estate/repos/{repo}` | Take a retired repo out of the estate and rejoin |
| `POST /v1/estate/catalog/draft` | Draft every domain's map entry and catalog: `{"prefix", "overrides", "existing"}`. Map entries carry `org`, `level: L0` (an owner raises it, in the tool) and `record_supports` (the highest level the mapped record supports) |
| `POST /v1/estate/plan` | The SDLC tool supplies `domain`, `program`, the approved Git `revision` and `components` (exact component IDs mapped to domain IDs). The reply echoes `brief.mapping_revision`. A missing or extra component requires a new review. |
| `GET /v1/estate/plan?domain=&program=&path=&level=` | A domain's draft modernization plan: brief and packages in order. A draft: the tool turns its packages into a program's steps, approved at the program's G1-P |
| `POST /v1/readiness` | The readiness report: `{"repo", "components"?, "head"?, "catalog"?, "adapter"?}` |
| `GET /v1/query/external?of=` | External systems and their users; with a component, its external dependencies; with a system, its users |
| `GET /v1/query/capabilities?q=` | Components that already do something |
| `GET /v1/query/consumers?of=` | Who calls a component, gRPC service, route or topic |
| `GET /v1/query/impact?of=&depth=` | Who is affected by a change, by level, and shared tables |
| `GET /v1/query/repos/{repo}/status` | Whether a repo is mapped (level L0) |

Local repositories must be under `VALXEL_ESTATE_MAPPER_REPO_ROOT`; anything else must be an https URL,
cloned shallow and blob-filtered.

## MCP tools

`find_capability`, `consumers_of`, `impact_of_change`, `estate_coverage`, `external_systems`,
`readiness_check` and `repo_status`: the same answers as the query routes, all read-only, all from the estate graph. Agents use them before they design a change.

`list_capabilities`, `level_report`, and, with `--programs`, `plan`, `next_packages` and `package`:
a domain's capabilities, which levels it supports, and the approved program's packages for the
orchestrator and domain agents.

## Telemetry

`serve` logs one JSON object per line at INFO, with the trace id when there is one. With
`OTEL_EXPORTER_OTLP_ENDPOINT` set (and the `telemetry` extra, which the image has), it exports over
OTLP (`telemetry.py`):

- traces: `estate_mapper.job`, a child of the tool's span when the tool sends a `traceparent`;
  `estate_mapper.repo` under it; `estate_mapper.model_call` for each live model call;
- metrics: `estate_mapper.jobs` (by outcome), `estate_mapper.job.duration`, `estate_mapper.units`
  (cached, valid, needs_review), `estate_mapper.model_calls`, `estate_mapper.tokens` (input,
  output), `estate_mapper.jobs.interrupted`.

They carry structure only: ids, repo names, counts, tokens, timings and outcomes. A failure is
marked by its error's type, not its message. Never code, file paths, prompts or model output.

## Data

Extracts are derived from the customer's code, so the store lives inside the customer's own
installation and Valxel holds none of it. Code reaches a model only through the LLM gateway, as the
job's data class allows. Runtime facts are edges and rates, never payloads.

## Not in this release

- Runtime latency and error budgets per edge (the observability server has the data; Estate Mapper doesn't read it yet).
- Characterization tests per package, and the orchestrator taking plans in: tool work, after hardening.
- A Postgres store with the Phase 1 tables; today's stores are in-memory and JSON files, for one
  instance. More than one instance needs Postgres and a shared job queue.
- An LLM-written component summary and the overview document; the overview is a document phase in
  the Valxel SDLC tool, with the adoption gate.
- The eval set's labels are `proposed`; a person confirms them before they gate a prompt change.

## License

Business Source License 1.1, the same terms as the Valxel SDLC tool. See [LICENSE](LICENSE).
