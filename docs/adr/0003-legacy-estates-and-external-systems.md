# ADR 0003: Legacy estates and external systems

Status: accepted

## Context

Brownfield estates still run J2EE and SOA: EJB 2.x and 3.x, SOAP services (JAX-WS, CXF, Axis,
Spring-WS), JMS and IBM MQ, Camel and Mule routes. Much of what they connect to is declared in
config and descriptors rather than code: datasources in app-server files, broker URLs and SOAP
addresses in Spring XML and YAML, URLs injected through `@Value("${key}")`. And most of what makes
a change risky sits outside the estate: payment processors, credit bureaus, mainframes, partner
SOAP services, shared databases, file drops. A graph that sees only HTTP, gRPC and Kafka between
mapped components misses most of this.

## Decision

- **Legacy calls are first-class edges.** EJB providers come from annotations, EJB 2.x classes and
  `ejb-jar.xml`, merged per bean with vendor descriptors' JNDI names; callers from `@EJB`,
  `ejb-ref`s and JNDI lookups. SOAP providers come from `@WebService`, `sun-jaxws.xml` and CXF
  endpoints; callers from generated stubs, `@WebServiceRef`, `Service.create`, `BindingProvider`
  addresses, Spring-WS, CXF clients and Axis locators. JMS, IBM MQ, Rabbit and Camel or Mule
  destinations join producers to consumers like Kafka topics.
- **Config is read, reduced to the system it names.** Spring YAML and properties (by profile),
  other `.properties`, `.env` templates, Helm values, Kubernetes ConfigMaps and container env,
  `web.xml` env entries, Spring XML bean properties, Tomcat, JBoss and WebLogic datasources. Only
  scheme, host, port, database or service name and an HTTP path are kept. Credentials, query
  strings and options are never stored, and evidence quotes the key, not the value. Files that
  hold secrets, test resources, build-tool wrappers, and dev, local and test profiles are skipped.
  XML is parsed with defusedxml.
- **`${key}` in code resolves through config.** A URL built from a field bound with
  `@Value("${key}")`, or a Feign or CXF client with `${key}` as its address, resolves to the host
  the component's config declares.
- **External systems are nodes.** Anything outside the mapped components becomes
  `external:<kind>:<label>`: `http` and `soap` hosts, `database` (`system@host/name`), `messaging`
  (`system@host`), `mail`, `file`, `directory`, `ejb` (app-server provider URLs, RMI) and `sdk`
  (a vendor SDK found from imports). A dotted host or an IP is outside the estate; a bare name or an
  in-cluster name is a service inside it. When a dotted host starts with a mapped component's
  name, the node says so (`possibly`) instead of guessing.
- **Exposure is recorded.** Ingress, OpenShift Routes, Helm ingress values, EAR context roots, and
  runtime entry points mark which components are reached from outside.
- **Runtime confirms external edges.** Traces name external systems the same way
  (`external:http:<host>`, `external:database:<system>@<host>/<db>`). A fact about a known host
  under another kind (SOAP seen as HTTP, a database without its name) confirms that system rather
  than adding a second node.
- **The catalog and readiness use them.** Catalog entries list external dependencies (with an
  owner-set `test_double`) and exposure; EJB and SOAP interfaces appear among what a component
  provides. The readiness check gains a sixth check: every external system a touched component
  reaches needs a sandbox, stub or contract to test against.

## Consequences

- The graph shows the riskiest interfaces, third parties and shared data stores, with evidence,
  before anyone designs a change.
- JNDI aliasing through vendor binding files (`ibm-web-bnd.xml`, `weblogic.xml` resource maps) isn't
  read yet, so a queue referenced by an alias may not join its consumer.
- Generated JAX-WS stubs that are built rather than committed aren't in the repo; their callers
  still show through `getXPort()` and `@WebServiceRef`, named by service.
- Config values resolved at deploy time (from a vault or the app server's console) leave
  `${key}` calls unresolved, and say which key was missing.
