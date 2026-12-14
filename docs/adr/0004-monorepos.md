# ADR 0004: Monorepos

Status: accepted

## Context

Many estates aren't one repo per service. A legacy system is often one large Maven or Gradle build
with dozens of modules; a modern one is often one repository holding the backend services, the
frontends and the shared libraries (npm, pnpm or yarn workspaces, Nx, Bazel). Estate Mapper already split
a repo into components by its Dockerfiles, charts and build modules and joined calls between them,
but a large monorepo exposed gaps: no way to map part of it, a repo-wide snapshot and freshness,
repo-wide owners and domains, libraries treated as services with nothing linking them to their
users, and frontend calls that pass through config, proxies and gateways before reaching a backend.

## Decision

- **Batches within a repo.** A job may scope a repo to paths (`services/payments/**`). Every run
  still lists the whole repo and reads its config (no model calls); only components in scope are
  mapped. A component outside the scope keeps the summary an earlier run produced, so batches within
  a repo build up one snapshot the way batches of repos build up one estate graph. Coverage lists
  the components not mapped yet.
- **Parallelism.** Units in one repo are mapped as many at a time as the shared cap on model calls
  allows, not four. Only the files that need mapping are read.
- **Per-component freshness.** Each component's directory tree at the commit it was mapped is
  recorded. Readiness compares those trees, so commits elsewhere in the repo don't make it stale,
  and a failed check names the paths to re-run.
- **Owners and domains by path.** CODEOWNERS rules apply per directory, the last match winning.
  Catalog drafts place components by path globs (`repo/services/**`) or by their CODEOWNERS team.
- **Roles and libraries.** Each module is a service, a frontend, a library or a test suite, from its
  build files (packaging, plugins, framework dependencies, Nx project type), its entry point (a
  Spring Boot, Quarkus, Micronaut or plain main class), an `index.html` entry page, or e2e tooling.
  Module dependencies become `module` edges, matched by artifact name across the whole estate:
  Maven `groupId:artifactId`, Gradle `project(':x')`, npm and workspace package names, Go module
  paths and `replace` directories, Python project names and path dependencies, Bazel labels.
  Bazel packages with a binary or image rule are services; the packages they depend on directly
  are libraries. Modules with the same directory name get their parent's name too.
- **Where frontend calls go.** Base URLs resolve from Angular environment files and from the keys
  bundlers ship to the browser (`VITE_`, `REACT_APP_`, `NEXT_PUBLIC_`, ...; a `.env` is never read
  for anything else). A relative call goes through the frontend's own proxy first (dev-server
  proxies, `setupProxy`, nginx `location`/`proxy_pass`), then to a component whose routes match
  under its context path (`server.servlet.context-path`), then to the gateway or ingress whose
  prefix covers it (Spring Cloud Gateway and Zuul routes, Ingress and Route paths). Gateways and
  proxies get edges to the backends they forward to.
- **Runtime checks only what traces show.** Readiness asks for runtime evidence on HTTP, gRPC,
  topic, SOAP and database edges. Module edges are build-time; EJB, mail, file, directory and SDK
  edges are listed for a manual look rather than failed.

## Consequences

- A large monorepo can be mapped area by area, by the teams that own it, and still ends up as one
  graph with the same edges as a single run.
- Changing a shared library shows every service and frontend that builds it in.
- Freshness and owners follow directories, which is how monorepo teams work.
- Libraries and frontends that Estate Mapper doesn't parse (a Kotlin library, a Svelte app) still appear,
  with their dependencies, because components come from build files, not from parsed code.
- TypeScript path aliases without workspace packages (older Nx) aren't read yet; projects linked
  only that way show no module edge.
