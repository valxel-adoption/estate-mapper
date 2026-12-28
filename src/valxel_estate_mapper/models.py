"""The records Estate Mapper produces. Every fact carries evidence that someone can check against the code."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, BaseModel, Field, StrictBool


def utcnow() -> datetime:
    return datetime.now(UTC)


class Evidence(BaseModel):
    """Where a fact comes from: a file and line at a commit, and optionally the words it rests on."""

    path: str
    line: int = Field(ge=1)
    quote: str | None = None


# --- Parser facts (C1): found deterministically, used to check what the model says ---------------


class Route(BaseModel):
    method: str  # GET, POST, ... or ANY
    path: str
    framework: str
    handler: str | None = None
    # Who may call it, as the code says: "authenticated", "anonymous", "roles: admin, ops", "policy: X".
    # None when the code says nothing at the route or its class (a global filter may still apply).
    auth: str | None = None
    evidence: Evidence


class GrpcService(BaseModel):
    service: str
    methods: list[str] = []
    evidence: Evidence


class Client(BaseModel):
    """An outbound call this code makes."""

    kind: Literal["http", "grpc", "feign", "ejb", "soap", "procedure"]
    # URL template (may start with ${config.key}), host, gRPC service, Feign client name, EJB name or
    # JNDI name, SOAP service name or endpoint URL, or a stored procedure ("pkg.proc", "dbo.proc")
    target: str
    method: str | None = None
    evidence: Evidence


class Topic(BaseModel):
    name: str
    direction: Literal["produce", "consume"]
    system: str = "kafka"  # kafka, jms, ibm-mq, activemq, amqp, celery, ...
    evidence: Evidence


class EjbBean(BaseModel):
    """An Enterprise JavaBean this code provides, from annotations or ejb-jar.xml."""

    name: str
    kind: Literal["stateless", "stateful", "singleton", "message-driven", "entity", "session"]
    interfaces: list[str] = []  # remote, local, home and business interfaces (simple names)
    jndi: list[str] = []
    implementation: str | None = None  # the bean class, when a descriptor names it
    evidence: Evidence


class SoapService(BaseModel):
    """A SOAP web service this code provides (JAX-WS, CXF, Axis, sun-jaxws.xml)."""

    name: str
    port: str | None = None
    interface: str | None = None
    address: str | None = None  # path the service is published at, when declared
    operations: list[str] = []
    evidence: Evidence


class SdkUse(BaseModel):
    """A vendor SDK or protocol library that talks to a system outside the estate. Feature-flag and
    telemetry SDKs are recorded on the component (they say what delivery the code is ready for) and
    don't become external systems."""

    system: str  # "aws-s3", "stripe", "ibm-mq", "smtp", "launchdarkly", "opentelemetry", ...
    kind: Literal["sdk", "messaging", "mail", "file", "directory", "database", "flags", "telemetry"]
    evidence: Evidence


class ConfigEndpoint(BaseModel):
    """A connection a config file or deployment descriptor declares. Only the parts needed to name
    the system are kept: never credentials, query strings or the raw value."""

    key: str
    kind: Literal["http", "soap", "database", "messaging", "mail", "file", "directory", "ejb"]
    system: str | None = None  # oracle, postgresql, ibm-mq, activemq, kafka, ...
    scheme: str | None = None
    host: str
    port: int | None = None
    name: str | None = None  # database, service or queue manager
    path: str | None = None  # for HTTP and SOAP endpoints
    profile: str | None = None  # Spring profile or environment the file belongs to
    evidence: Evidence

    def url(self) -> str:
        port = f":{self.port}" if self.port else ""
        return f"{self.scheme or 'http'}://{self.host}{port}{self.path or ''}"


class ConfigValue(BaseModel):
    """A base URL or path a config file gives a key, when it names no host: "/api", a context path.
    Absolute URLs are ConfigEndpoints."""

    key: str
    value: str
    evidence: Evidence


class Rewrite(BaseModel):
    """A proxy rule: requests under `prefix` go to `host` (when it names one), with the prefix
    stripped, replaced, or `strip` leading segments removed. From dev-server proxies, nginx, and
    Spring Cloud Gateway routes."""

    prefix: str
    host: str | None = None
    replacement: str | None = None  # what the prefix becomes; None keeps it
    strip: int = 0  # leading path segments removed (StripPrefix)
    evidence: Evidence

    def apply(self, path: str) -> str | None:
        base = self.prefix.rstrip("*").rstrip("/") or "/"
        if not (path == base or path.startswith(base.rstrip("/") + "/") or base == "/"):
            return None
        if self.strip:
            parts = [p for p in path.split("/") if p]
            return "/" + "/".join(parts[self.strip :])
        if self.replacement is not None:
            rest = path[len(base.rstrip("/")) :] if base != "/" else path
            return ("/" + self.replacement.strip("/") + "/" + rest.lstrip("/")).replace("//", "/").rstrip("/") or "/"
        return path


class Exposure(BaseModel):
    """How a component is reached from outside: an ingress or route, an EAR context root, or
    traffic seen entering it at runtime."""

    via: Literal["ingress", "route", "context-root", "runtime"]
    service: str | None = None  # the name the manifest routes to; matched to a component
    component: str | None = None  # "repo/component", once matched
    host: str | None = None
    paths: list[str] = []
    evidence: Evidence | None = None


class Entity(BaseModel):
    """A table the code owns or reads through an ORM, or one a migration creates."""

    name: str
    table: str
    access: Literal["read", "write"] | None = None  # from the SQL verb; None when an ORM hides it
    evidence: Evidence


class Schedule(BaseModel):
    """Work that runs on a timer rather than on a request: a cron expression, a fixed rate, a database
    scheduler job, a Kubernetes CronJob, or a hosted background loop."""

    name: str
    trigger: str  # "cron 0 2 * * *", "every 5000 ms", "FREQ=DAILY;BYHOUR=2", "background service"
    evidence: Evidence


class Procedure(BaseModel):
    """A stored procedure or function the code defines: "pkg.proc" in a PL/SQL package, "dbo.proc" or
    "proc" in T-SQL. Lower case, as both databases compare unquoted names without case."""

    name: str
    evidence: Evidence


class ConfigKey(BaseModel):
    key: str
    evidence: Evidence


class UnitFacts(BaseModel):
    routes: list[Route] = []
    grpc_services: list[GrpcService] = []
    clients: list[Client] = []
    topics: list[Topic] = []
    entities: list[Entity] = []
    config_keys: list[ConfigKey] = []
    ejbs: list[EjbBean] = []
    soap_services: list[SoapService] = []
    sdk_uses: list[SdkUse] = []
    config_endpoints: list[ConfigEndpoint] = []
    exposures: list[Exposure] = []
    config_values: list[ConfigValue] = []
    rewrites: list[Rewrite] = []
    procedures: list[Procedure] = []
    schedules: list[Schedule] = []
    parse_errors: list[str] = []  # files a parser pack failed on

    def extend(self, other: UnitFacts) -> None:
        for name in UnitFacts.model_fields:
            getattr(self, name).extend(getattr(other, name))

    def is_empty(self) -> bool:
        return not any(getattr(self, name) for name in UnitFacts.model_fields)


# --- Planning (C1) ---------------------------------------------------------------------------------


class FileRef(BaseModel):
    path: str
    blob_sha: str
    size: int
    language: str


class Unit(BaseModel):
    """A group of files read together: one package or directory, within a token budget."""

    repo: str
    unit_id: str  # stable within a repo, e.g. "src/main/java/com/acme/orders#1"
    language: str
    files: list[FileRef]
    est_tokens: int
    cache_key: str


class RepoInventory(BaseModel):
    """What Discover finds in one repo without any model call."""

    repo: str
    commit: str
    languages: dict[str, int]  # language -> files
    build_tools: list[str]
    ci: list[str]
    deploy: list[str]
    owners: list[str]  # from CODEOWNERS, else most frequent committers
    components: list[Component] = []


class ArtifactRef(BaseModel):
    """A dependency on another module by its published name: "com.acme:policy-common" (Maven),
    "@acme/ui" (npm), "github.com/acme/lib" (Go), "acme-core" (Python), "repo::lib:core" (Gradle)."""

    artifact: str
    evidence: Evidence


class Component(BaseModel):
    """Something that builds on its own: a Dockerfile, a chart, a build module or a Bazel binary.
    Its role says whether it deploys (a service or a frontend) or is a library others build in."""

    repo: str
    name: str
    root: str  # directory the component builds from
    kind: Literal["dockerfile", "chart", "build", "bazel"]
    role: Literal["service", "frontend", "library", "test", "unknown"] = "unknown"
    artifacts: list[str] = []  # names other modules depend on it by
    depends_on: list[ArtifactRef] = []  # other modules it builds against (matched to components in the join)
    owners: list[str] = []  # CODEOWNERS rules that cover its directory
    evidence: Evidence


RepoInventory.model_rebuild()


# --- Map and validate (C2, C3) -------------------------------------------------------------------


class Claim(BaseModel):
    text: str
    evidence: list[Evidence] = Field(min_length=1)


class ExtractEndpoint(BaseModel):
    method: str
    path: str
    purpose: str
    evidence: Evidence


class ExtractCapability(BaseModel):
    """Something the business relies on this code to do: "adjudicate a claim", "price a policy". It
    names the endpoints, topics and tables that realise it, as the unit's own record lists them."""

    name: str
    description: str
    uses: list[str] = []
    evidence: list[Evidence] = Field(min_length=1)


class ExtractCall(BaseModel):
    target: str
    kind: Literal["http", "grpc", "topic", "table", "procedure", "other"]
    purpose: str
    evidence: Evidence


class UnitExtract(BaseModel):
    """What the model says one unit does. Every item points at code."""

    responsibilities: list[Claim] = []
    endpoints: list[ExtractEndpoint] = []
    outbound_calls: list[ExtractCall] = []
    domain_terms: list[str] = []
    config_keys: list[str] = []
    decisions: list[Claim] = []
    risks: list[Claim] = []
    capabilities: list[ExtractCapability] = []


class ExtractStatus(StrEnum):
    VALID = "valid"
    NEEDS_REVIEW = "needs_review"
    SUPERSEDED = "superseded"


class ExtractRecord(BaseModel):
    cache_key: str
    repo: str
    unit_id: str
    files: list[str] = []
    est_tokens: int = 0
    status: ExtractStatus
    extract: UnitExtract | None
    facts: UnitFacts
    errors: list[str] = []
    attempts: int = 1
    model: str
    data_class: str
    # What the model found in the code that the parser didn't: parser gaps to fix, not model errors.
    findings: list[str] = []
    reviewed: int = 0  # claims the reviewer checked
    rejected: list[str] = []  # the reviewer's reasons for claims it found unsupported
    batch: str | None = None  # the batch the unit's answer came from, when it went by batch
    round: int = 1
    created_at: datetime = Field(default_factory=utcnow)


# --- Reduce and join (C4) ------------------------------------------------------------------------


class Capability(BaseModel):
    """A capability of one component: the map step's proposals from its units, merged by name."""

    id: str  # "<repo>/<component>#<slug>"
    name: str
    description: str
    component: str  # "<repo>/<component>"
    uses: list[str] = []
    evidence: list[Evidence] = []
    source: Literal["model", "routes"] = "model"  # "routes": a placeholder from an offline run


class ComponentSummary(BaseModel):
    repo: str
    component: str
    units: list[str]
    responsibilities: list[Claim] = []
    provides_routes: list[Route] = []
    provides_grpc: list[GrpcService] = []
    produces: list[Topic] = []
    consumes: list[Topic] = []
    calls: list[Client] = []
    tables: list[Entity] = []
    domain_terms: list[str] = []
    provides_ejb: list[EjbBean] = []
    provides_soap: list[SoapService] = []
    sdk_uses: list[SdkUse] = []
    config_endpoints: list[ConfigEndpoint] = []
    exposures: list[Exposure] = []
    config_values: list[ConfigValue] = []
    rewrites: list[Rewrite] = []
    provides_procedures: list[Procedure] = []
    endpoints: list[ExtractEndpoint] = []  # with the model's purpose for each
    rules: list[Claim] = []  # the model's decisions: business rules and design choices, with quotes
    risks: list[Claim] = []
    capabilities: list[Capability] = []
    schedules: list[Schedule] = []
    flags: list[str] = []  # feature-flag SDKs the code uses
    telemetry: list[str] = []  # tracing and metrics SDKs the code uses
    tested_routes: list[str] = []  # routes its test files call
    root: str = "."
    role: Literal["service", "frontend", "library", "test", "unknown"] = "unknown"
    artifacts: list[str] = []
    depends_on: list[ArtifactRef] = []
    owners: list[str] = []

    def context_path(self) -> str:
        """The prefix the component's server puts before every route (server.servlet.context-path)."""
        for v in self.config_values:
            if v.key == "context-path":
                return "/" + v.value.strip("/") if v.value.strip("/") else ""
        return ""


class EdgeKind(StrEnum):
    HTTP = "http"
    GRPC = "grpc"
    TOPIC = "topic"  # any message destination inside the estate: Kafka topics, JMS and MQ queues
    TABLE = "table"
    MODULE = "module"  # builds against another module of the estate (a shared library)
    EJB = "ejb"
    SOAP = "soap"
    DATABASE = "database"
    MESSAGING = "messaging"  # a broker or queue manager outside the estate
    MAIL = "mail"
    FILE = "file"  # SFTP, FTP, file drops
    DIRECTORY = "directory"  # LDAP
    SDK = "sdk"  # a vendor SDK: cloud services, payment processors, SaaS
    PROCEDURE = "procedure"  # a call into a stored procedure another component defines


class ExternalSystem(BaseModel):
    """Something the estate talks to that isn't one of its mapped components: a third-party API,
    a shared database, a queue manager, a mail or file server, a vendor SDK's service."""

    id: str  # "external:<kind>:<label>", e.g. external:http:api.stripe.com, external:database:oracle@db01/ledger
    kind: EdgeKind
    label: str
    sources: list[str] = []  # code, config, sdk, runtime
    evidence: list[Evidence] = []
    possibly: str | None = None  # a mapped component whose name the host starts with


class RuntimeStatus(StrEnum):
    CONFIRMED = "confirmed"  # in the code and seen at runtime
    CODE_ONLY = "code_only"  # in the code, not seen in the window
    RUNTIME_ONLY = "runtime_only"  # seen at runtime, not found in the code
    UNKNOWN = "unknown"  # no runtime evidence for this kind of edge


class Edge(BaseModel):
    source: str  # "repo/component"
    target: str | None  # "repo/component", or None when no provider was found in scope
    kind: EdgeKind
    detail: str  # route, gRPC method, topic or table
    evidence: list[Evidence] = []
    runtime: RuntimeStatus = RuntimeStatus.UNKNOWN
    calls_per_min: float | None = None


class RuntimeFact(BaseModel):
    """An edge seen at runtime by Discover: traffic, never payloads."""

    source: str
    target: str
    kind: EdgeKind
    detail: str
    calls_per_min: float | None = None
    window: str
    rate_basis: str = "unknown"


class Observation(BaseModel):
    source: Literal["jaeger", "otlp_file", "service_graph"]
    observed_at: AwareDatetime
    fetched_at: AwareDatetime
    window: str = Field(pattern=r"^[1-9]\d*[mhd]$")
    complete: StrictBool
    facts: list[RuntimeFact] = Field(max_length=10_000)


class SourceState(Observation):
    pushed_at: AwareDatetime
    last_complete: AwareDatetime | None = None
    last_complete_push: AwareDatetime | None = None


class SystemGraph(BaseModel):
    components: list[ComponentSummary]
    edges: list[Edge]
    shared_tables: dict[str, list[str]] = {}  # table -> components that touch it
    table_access: dict[str, dict[str, str]] = {}  # table -> component -> read, write, both or unknown
    unresolved_calls: list[Edge] = []
    externals: list[ExternalSystem] = []
    exposures: list[Exposure] = []
    # Persist with the graph in a single write. Keep raw unresolved facts out of public graph responses.
    observations: dict[str, SourceState] = Field(default_factory=dict, exclude=True)
    built_at: datetime | None = None

    def stored(self) -> dict:
        return {
            **self.model_dump(mode="json"),
            "observations": {k: v.model_dump(mode="json") for k, v in self.observations.items()},
        }

    component_commits: dict[str, str] = {}  # repo/component -> revision used for this graph


class RepoSnapshot(BaseModel):
    """What the estate knows about one repo: its latest mapping. The estate graph is the join of
    every repo's latest snapshot, so a batch mapped later links to batches mapped earlier."""

    repo: str  # the repo's name in the estate: "owner/name" for https URLs, the directory name otherwise
    source: str  # the URL or resolved path it was mapped from
    commit: str
    job_id: str
    data_class: str = "general"
    mapped_at: datetime = Field(default_factory=utcnow)
    units: int = 0
    needs_review: int = 0
    owners: list[str] = []  # CODEOWNERS, else most frequent committers
    components_discovered: list[str] = []  # every component in the repo, mapped or not yet
    component_commits: dict[str, str] = {}  # component -> commit its summary was mapped at
    component_trees: dict[str, str] = {}  # component -> git tree of its directory at that commit
    repo_paths: list[str] | None = None  # tracked files at commit, absent in older snapshots
    test_files: dict[str, int] = {}  # component -> test files under its root
    declared: DeclaredContracts = Field(default_factory=lambda: DeclaredContracts())
    summaries: list[ComponentSummary] = []


class DeclaredContracts(BaseModel):
    """Interfaces the repo declares in contract files (OpenAPI, .proto), as opposed to ones found in code."""

    routes: list[str] = []  # "METHOD /path"
    grpc: list[str] = []  # service names
    soap: list[str] = []  # WSDL service names


# --- Jobs ----------------------------------------------------------------------------------------


class RepoScope(BaseModel):
    repo: str  # local path or clone URL
    commit: str = "HEAD"
    # Only map components under these paths (globs, from the repo root: "services/payments/**").
    # Empty means the whole repo. Components outside the scope keep what an earlier run found.
    paths: list[str] = []


class JobStage(StrEnum):
    QUEUED = "queued"
    DISCOVER = "discover"
    PLAN = "plan"
    MAP = "map"
    REDUCE = "reduce"
    DONE = "done"
    FAILED = "failed"


class JobCounts(BaseModel):
    files: dict[str, int] = {}  # every file in scope: "mapped", or why it was left out
    units: int = 0
    cached: int = 0
    mapped: int = 0
    valid: int = 0
    needs_review: int = 0
    model_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    parse_failures: dict[str, int] = {}  # language -> files its parser failed on
    findings: int = 0  # things the model found that the parsers missed
    reviewed: int = 0  # claims the reviewer checked
    rejected: int = 0  # claims it found unsupported
    audit_sampled: int = 0  # accepted units re-checked by the sampling audit
    audit_claims: int = 0
    audit_agreed: int = 0
    batches: int = 0
    problems: list[str] = []  # broken run invariants: a file in two units, a unit over budget


class Job(BaseModel):
    job_id: str
    scope: list[RepoScope]
    data_class: str = "general"
    stage: JobStage = JobStage.QUEUED
    repos: dict[str, JobStage] = {}  # each repo's own stage; repos in a job run in parallel
    round: int = 0
    counts: JobCounts = Field(default_factory=JobCounts)
    error: str | None = None
    created_at: datetime = Field(default_factory=utcnow)
    stage_started_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


RepoSnapshot.model_rebuild()
