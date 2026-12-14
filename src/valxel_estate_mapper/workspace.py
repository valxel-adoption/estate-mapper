"""What each module of a repo is, from its build files: whether it deploys (a service or a
frontend) or is a library others build in, the names others depend on it by, and the modules it
builds against. Plus who owns each directory, from CODEOWNERS.

Monorepos hold many of these: a Maven reactor or Gradle build with dozens of modules, npm, pnpm or
yarn workspaces, an Nx or Bazel workspace with apps and libraries side by side. Reading them is
what lets a change to a shared library show its impact on everything that builds against it.

Build files come from customer repositories: XML is parsed with defusedxml, TOML with tomllib,
JSON with json; nothing is executed."""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import tomllib

from defusedxml import ElementTree as SafeET

from .gitutil import BlobReader, TreeEntry
from .models import ArtifactRef, Component, Evidence
from .planner import is_skipped

MAX_BYTES = 1_000_000

_FRONTEND_DEPS = {
    "react",
    "react-dom",
    "vue",
    "@angular/core",
    "svelte",
    "next",
    "nuxt",
    "@remix-run/react",
    "solid-js",
    "preact",
    "@sveltejs/kit",
    "gatsby",
    "@ionic/angular",
    "react-native",
    "expo",
}
_SERVER_DEPS = {
    "express",
    "@nestjs/core",
    "fastify",
    "koa",
    "@hapi/hapi",
    "hapi",
    "apollo-server",
    "@apollo/server",
    "restify",
    "@adonisjs/core",
    "loopback",
    "@loopback/core",
    "sails",
    "hono",
}
_PY_SERVICE_DEPS = {
    "fastapi",
    "flask",
    "django",
    "uvicorn",
    "gunicorn",
    "celery",
    "starlette",
    "aiohttp",
    "tornado",
    "sanic",
    "pyramid",
    "falcon",
}
_GRADLE_SERVICE = re.compile(
    r"""(org\.springframework\.boot|['"]?application['"]?\s*[\n)]|\bid\s*\(?\s*['"]application['"]|"""
    r"""\bwar\b|io\.quarkus|io\.micronaut\.application|com\.android\.application|org\.jetbrains\.compose)"""
)
_GRADLE_PROJECT_DEP = re.compile(r"""project\(\s*(?:path\s*[:=]\s*)?['"](:[\w:.-]+)['"]""")
_GRADLE_ACCESSOR_DEP = re.compile(r"""\bprojects\.([\w.]+)""")
_BAZEL_BINARY = re.compile(
    r"\b(java_binary|go_binary|py_binary|nodejs_binary|js_binary|ts_project_binary|cc_binary|scala_binary|"
    r"kt_jvm_binary|container_image|oci_image|java_image|go_image|py_image|nodejs_image|py3_image)\s*\("
)
_BAZEL_DEP = re.compile(r"""["'](//[\w./-]*)(?::[\w.-]+)?["']""")
_GO_REQUIRE = re.compile(r"^\s*(?:require\s+)?([\w.-]+\.[\w./-]+)\s+v[\w.+-]+", re.M)
_GO_REPLACE = re.compile(r"^\s*(?:replace\s+)?([\w.-]+\.[\w./-]+)(?:\s+v\S+)?\s*=>\s*(\.{1,2}/[\w./-]+)", re.M)


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(el, name: str) -> str | None:
    for c in el:
        if _local(c.tag) == name and c.text:
            return c.text.strip()
    return None


def _ev(path: str) -> Evidence:
    return Evidence(path=path, line=1)


def _read(reader: BlobReader, entries: dict[str, TreeEntry], path: str) -> str | None:
    e = entries.get(path)
    if e is None or e.size > MAX_BYTES:
        return None
    return reader.read(e.blob_sha).decode("utf-8", "replace")


class _Module:
    def __init__(
        self, role: str = "unknown", artifacts: list[str] | None = None, deps: list[ArtifactRef] | None = None
    ):
        self.role = role
        self.artifacts = artifacts or []
        self.deps = deps or []


def _maven(path: str, text: str) -> _Module:
    try:
        root = SafeET.fromstring(text.encode(), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except Exception:
        return _Module()
    parent = next((c for c in root if _local(c.tag) == "parent"), None)
    group = _child(root, "groupId") or (_child(parent, "groupId") if parent is not None else None)
    artifact = _child(root, "artifactId")
    packaging = (_child(root, "packaging") or "jar").lower()
    plugins = " ".join(
        _local(e.tag) + ":" + (e.text or "") for e in root.iter() if _local(e.tag) in ("artifactId", "mainClass")
    )
    if packaging in ("war", "ear", "rar", "ejb", "sar"):
        role = "service"
    elif packaging == "pom":
        role = "library"
    elif re.search(
        r"spring-boot-maven-plugin|quarkus-maven-plugin|micronaut-maven-plugin|mainClass:|"
        r"appassembler|jib-maven-plugin|liberty-maven-plugin|wildfly-maven-plugin",
        plugins,
    ):
        role = "service"
    else:
        role = "library"
    deps = []
    for section in root:
        if _local(section.tag) != "dependencies":  # not dependencyManagement: those are only versions
            continue
        for d in section:
            g, a = _child(d, "groupId"), _child(d, "artifactId")
            if g and a and "${" not in g + a:
                deps.append(ArtifactRef(artifact=f"{g}:{a}", evidence=_ev(path)))
    return _Module(role, [f"{group}:{artifact}"] if group and artifact else [], deps)


_DOTNET_TEST_PACKAGES = re.compile(r"^(Microsoft\.NET\.Test\.Sdk|xunit|NUnit|MSTest\.TestFramework)$", re.I)


def _csproj(path: str, text: str) -> _Module:
    """A .NET project: a web or worker SDK, or an executable, deploys; a test SDK reference makes it
    a test project; anything else is a library. Others depend on it by its assembly name."""
    try:
        root = SafeET.fromstring(text.encode(), forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except Exception:
        return _Module()
    stem = posixpath.basename(path).removesuffix(".csproj")
    values = {_local(e.tag): (e.text or "").strip() for e in root.iter() if e.text and e.text.strip()}
    sdk = (root.get("Sdk") or "").lower()
    refs = [
        (e.get("Include") or "", _local(e.tag))
        for e in root.iter()
        if _local(e.tag) in ("ProjectReference", "PackageReference")
    ]
    if any(k == "PackageReference" and _DOTNET_TEST_PACKAGES.match(name) for name, k in refs):
        role = "test"
    elif (
        sdk.endswith((".web", ".worker", ".blazorwebassembly"))
        or values.get("OutputType", "").lower() in ("exe", "winexe")
        or "Microsoft.WebApplication.targets" in text
    ):
        role = "service"
    else:
        role = "library"
    deps = []
    for name, kind in refs:
        if kind == "ProjectReference" and name:
            other = posixpath.basename(name.replace("\\", "/")).removesuffix(".csproj")
            deps.append(ArtifactRef(artifact=f"dotnet:{other}", evidence=_ev(path)))
        elif kind == "PackageReference" and name:
            deps.append(ArtifactRef(artifact=f"dotnet:{name}", evidence=_ev(path)))
    names = {f"dotnet:{stem}"} | ({f"dotnet:{values['AssemblyName']}"} if values.get("AssemblyName") else set())
    if values.get("PackageId"):
        names.add(f"dotnet:{values['PackageId']}")
    return _Module(role, sorted(names), deps)


def _gradle_path(repo: str, root: str) -> str:
    return f"{repo}::" + ("" if root == "." else ":" + root.replace("/", ":"))


def _gradle(repo: str, path: str, root: str, text: str) -> _Module:
    role = "service" if _GRADLE_SERVICE.search(text) else "library"
    deps = [ArtifactRef(artifact=f"{repo}::{m}", evidence=_ev(path)) for m in _GRADLE_PROJECT_DEP.findall(text)]
    for accessor in _GRADLE_ACCESSOR_DEP.findall(text):
        # Type-safe accessors: projects.libs.coreUtils -> :libs:core-utils
        parts = [re.sub(r"(?<!^)([A-Z])", r"-\1", p).lower() for p in accessor.split(".")]
        deps.append(ArtifactRef(artifact=f"{repo}::" + ":" + ":".join(parts), evidence=_ev(path)))
    return _Module(role, [_gradle_path(repo, root)], deps)


def _npm(path: str, text: str, nx: dict | None) -> _Module:
    try:
        pkg = json.loads(text)
    except ValueError:
        return _Module()
    if not isinstance(pkg, dict):
        return _Module()
    names = {}
    for key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        if isinstance(pkg.get(key), dict):
            names.update(pkg[key])
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    runnable = any(k in scripts for k in ("start", "dev", "serve", "start:prod"))
    if nx and nx.get("projectType") in ("application", "library"):
        role = (
            "library" if nx["projectType"] == "library" else ("frontend" if _FRONTEND_DEPS & set(names) else "service")
        )
    elif _FRONTEND_DEPS & set(names) and runnable and not (pkg.get("main") or pkg.get("exports")):
        role = "frontend"
    elif _SERVER_DEPS & set(names) and runnable:
        role = "service"
    elif pkg.get("main") or pkg.get("exports") or pkg.get("module") or pkg.get("types") or pkg.get("private") is False:
        role = "library"
    elif _FRONTEND_DEPS & set(names) and ("build" in scripts or runnable):
        role = "frontend"
    else:
        role = "unknown"
    deps = [ArtifactRef(artifact=n, evidence=_ev(path)) for n in names]
    return _Module(role, [pkg["name"]] if isinstance(pkg.get("name"), str) else [], deps)


def _go(path: str, root: str, text: str, files: list[str]) -> _Module:
    m = re.search(r"^\s*module\s+(\S+)", text, re.M)
    under = [f for f in files if f.startswith("" if root == "." else root + "/")]
    service = any(posixpath.basename(f) == "main.go" for f in under) or any("/cmd/" in "/" + f for f in under)
    deps = [ArtifactRef(artifact=r, evidence=_ev(path)) for r in _GO_REQUIRE.findall(text)]
    for _module, rel in _GO_REPLACE.findall(text):
        target = posixpath.normpath(posixpath.join(root, rel))
        deps.append(ArtifactRef(artifact=f"dir:{target}", evidence=_ev(path)))
    return _Module("service" if service else "library", [m.group(1)] if m else [], deps)


def _python(path: str, text: str) -> _Module:
    name, deps, scripts = None, [], False
    if path.endswith("pyproject.toml"):
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            return _Module()
        project = doc.get("project") or {}
        poetry = (doc.get("tool") or {}).get("poetry") or {}
        name = project.get("name") or poetry.get("name")
        reqs = list(project.get("dependencies") or [])
        reqs += list((poetry.get("dependencies") or {}).keys())
        scripts = bool(project.get("scripts") or poetry.get("scripts"))
        for spec in (poetry.get("dependencies") or {}).values():
            if isinstance(spec, dict) and spec.get("path"):
                deps.append(
                    ArtifactRef(
                        artifact=f"dir:{posixpath.normpath(posixpath.join(posixpath.dirname(path), spec['path']))}",
                        evidence=_ev(path),
                    )
                )
    else:  # setup.py: read, never run
        m = re.search(r"""name\s*=\s*['"]([\w.-]+)['"]""", text)
        name = m.group(1) if m else None
        reqs = (
            re.findall(r"""['"]([A-Za-z][\w.-]*)\s*(?:[<>=!~;\[]|['"])""", text.split("install_requires", 1)[-1][:4000])
            if "install_requires" in text
            else []
        )
    clean = sorted(
        {
            re.split(r"[<>=!~;\[\s(]", r, maxsplit=1)[0].lower().replace("_", "-")
            for r in reqs
            if isinstance(r, str) and r
        }
    )
    deps += [ArtifactRef(artifact=r, evidence=_ev(path)) for r in clean if r != "python"]
    role = "service" if scripts or _PY_SERVICE_DEPS & set(clean) else "library"
    return _Module(role, [name.lower().replace("_", "-")] if name else [], deps)


def _bazel_deps(repo: str, path: str, text: str) -> list[ArtifactRef]:
    return [
        ArtifactRef(artifact=f"dir:{label[2:].rstrip('/') or '.'}", evidence=_ev(path))
        for label in sorted(set(_BAZEL_DEP.findall(text)))
    ]


def bazel_components(repo: str, entries: list[TreeEntry], reader: BlobReader, name_of) -> list[Component]:
    """A Bazel package with a binary or image rule deploys on its own. The packages those binaries
    depend on directly become library components, so a change to one shows who builds it in; the
    rest of a large Bazel tree stays code inside whichever component holds it."""
    builds: dict[str, str] = {}
    for e in entries:
        if posixpath.basename(e.path) in ("BUILD", "BUILD.bazel") and not is_skipped(e.path) and e.size <= MAX_BYTES:
            builds[posixpath.dirname(e.path) or "."] = e.path
    out: list[Component] = []
    libraries: set[str] = set()
    for root, path in sorted(builds.items()):
        text = reader.read(next(x.blob_sha for x in entries if x.path == path)).decode("utf-8", "replace")
        if not _BAZEL_BINARY.search(text):
            continue
        deps = _bazel_deps(repo, path, text)
        libraries |= {d.artifact[4:] for d in deps}
        out.append(
            Component(
                repo=repo,
                name=name_of(repo, root),
                root=root,
                kind="bazel",
                role="service",
                artifacts=[f"dir:{root}"],
                depends_on=deps,
                evidence=_ev(path),
            )
        )
    binaries = {c.root for c in out}
    for root in sorted(libraries - binaries):
        if root in builds:
            out.append(
                Component(
                    repo=repo,
                    name=name_of(repo, root),
                    root=root,
                    kind="bazel",
                    role="library",
                    artifacts=[f"dir:{root}"],
                    evidence=_ev(builds[root]),
                )
            )
    return out


def gradle_modules(entries: dict[str, TreeEntry], reader: BlobReader) -> list[str]:
    """Directories settings.gradle includes; some modules are configured from the root and have no
    build file of their own."""
    dirs: list[str] = []
    for settings in ("settings.gradle", "settings.gradle.kts"):
        text = _read(reader, entries, settings)
        if not text:
            continue
        for block in re.findall(r"\binclude\s*\(?([^\n)]*)", text):
            for name in re.findall(r"""['"]:?([\w:.-]+)['"]""", block):
                dirs.append(name.replace(":", "/"))
    return dirs


_TEST_CONFIGS = {
    "cypress.config.ts",
    "cypress.config.js",
    "cypress.json",
    "playwright.config.ts",
    "playwright.config.js",
    "wdio.conf.js",
    "wdio.conf.ts",
    "protractor.conf.js",
    "nightwatch.conf.js",
}
_ENTRY_FILE = re.compile(r"(Application|App|Main|Server|Launcher|Bootstrap)\.(java|kt|scala|groovy)$")
_ENTRY_CODE = re.compile(
    rb"@SpringBootApplication|@QuarkusMain|@MicronautApplication|@EnableAutoConfiguration|"
    rb"public\s+static\s+void\s+main\s*\(|\bfun\s+main\s*\(|io\.micronaut\.runtime\.Micronaut\.run|"
    rb"Quarkus\.run\("
)


def _has_entrypoint(root: str, entries: list[TreeEntry], reader: BlobReader) -> bool:
    """Whether a JVM module has a main class: a Spring Boot, Quarkus or Micronaut application, or a
    plain main. Build plugins are often declared once in a parent pom, so the module's own build
    file can't tell; its code can. Only likely file names are read."""
    base = "" if root == "." else root + "/"
    candidates = [
        e
        for e in entries
        if e.path.startswith(base) and "/src/main/" in "/" + e.path and _ENTRY_FILE.search(e.path) and e.size < 200_000
    ]
    return any(_ENTRY_CODE.search(reader.read(e.blob_sha)) for e in candidates[:20])


def describe(repo: str, components: list[Component], entries: list[TreeEntry], reader: BlobReader) -> list[Component]:
    """Fill in each component's role, artifacts and module dependencies from its build files, and
    resolve dependencies on sibling directories to their artifacts."""
    by_path = {e.path: e for e in entries}
    files = [e.path for e in entries]
    csprojs: dict[str, list[str]] = {}
    for f in files:
        if f.endswith(".csproj"):
            csprojs.setdefault(posixpath.dirname(f), []).append(f)
    out = []
    for c in components:
        base = "" if c.root == "." else c.root + "/"
        mods: list[_Module] = []
        nx_text = _read(reader, by_path, base + "project.json")
        nx = None
        if nx_text:
            try:
                nx = json.loads(nx_text)
            except ValueError:
                nx = None
        if (t := _read(reader, by_path, base + "pom.xml")) is not None:
            mods.append(_maven(base + "pom.xml", t))
        for g in ("build.gradle", "build.gradle.kts"):
            if (t := _read(reader, by_path, base + g)) is not None:
                mods.append(_gradle(repo, base + g, c.root, t))
        if (t := _read(reader, by_path, base + "package.json")) is not None:
            mods.append(_npm(base + "package.json", t, nx))
        elif nx is not None and nx.get("projectType") in ("application", "library"):
            mods.append(_Module("library" if nx["projectType"] == "library" else "service", [nx.get("name", c.name)]))
        if (t := _read(reader, by_path, base + "go.mod")) is not None:
            mods.append(_go(base + "go.mod", c.root, t, files))
        for f in csprojs.get("" if c.root == "." else c.root, []):
            if (t := _read(reader, by_path, f)) is not None:
                mods.append(_csproj(f, t))
        for py in ("pyproject.toml", "setup.py"):
            if (t := _read(reader, by_path, base + py)) is not None:
                mods.append(_python(base + py, t))
                break
        role = c.role
        if c.kind == "bazel":
            pass  # a binary or image rule says service; a package binaries build in says library
        elif c.kind in ("dockerfile", "chart"):
            # It deploys; a frontend if its own package says so.
            role = "frontend" if any(m.role == "frontend" for m in mods) else "service"
        elif mods:
            roles = [m.role for m in mods if m.role != "unknown"]
            jvm = any((base + f) in by_path for f in ("pom.xml", "build.gradle", "build.gradle.kts"))
            if jvm and "service" not in roles and _has_entrypoint(c.root, entries, reader):
                roles.append("service")
            role = (
                "frontend"
                if "frontend" in roles
                else "service"
                if "service" in roles
                else roles[0]
                if roles
                else "unknown"
            )
        files_here = [f for f in files if f.startswith(base)] if base else files
        names_here = {posixpath.basename(f) for f in files_here if f.count("/") - base.count("/") <= 2}
        if c.name.endswith(("-e2e", "_e2e", "-it")) or names_here & _TEST_CONFIGS:
            role = "test"  # end-to-end and integration suites: they drive the apps, nobody calls them
        elif role in ("service", "unknown") and any(
            f in (base + "index.html", base + "src/index.html", base + "public/index.html") for f in files_here
        ):
            role = "frontend"  # an entry page: Angular, Vite, CRA
        artifacts = sorted({a for m in mods for a in m.artifacts} | set(c.artifacts) | {f"dir:{c.root}"})
        deps = list(c.depends_on) + [d for m in mods for d in m.deps]
        out.append(c.model_copy(update={"role": role, "artifacts": artifacts, "depends_on": deps}))
    return out


# --- CODEOWNERS -----------------------------------------------------------------------------------


def codeowners_rules(text: str) -> list[tuple[str, list[str]]]:
    rules = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        pattern, *owners = line.split()
        rules.append((pattern, [o for o in owners if o.startswith("@") or "@" in o]))
    return rules


def _covers(pattern: str, directory: str) -> bool:
    """Whether a CODEOWNERS pattern covers a directory (or files directly in it), with GitHub's
    gitignore-style rules: a leading slash anchors, a trailing slash means a directory, a bare name
    matches at any depth."""
    d = "" if directory == "." else directory.strip("/")
    if pattern in ("*", "**", "/", "/**", "/*"):
        return True
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    p = pattern.strip("/").removesuffix("/**").removesuffix("/*")
    if not p:
        return True
    if any(ch in p for ch in "*?["):
        candidates = [d] if anchored else [d, *["/".join(d.split("/")[i:]) for i in range(1, len(d.split("/")))]]
        return any(fnmatch.fnmatch(x, p) or fnmatch.fnmatch(x, p + "/*") for x in candidates if x)
    if anchored:
        return d == p or d.startswith(p + "/")
    parts = d.split("/")
    return p in parts or any("/".join(parts[i : i + p.count("/") + 1]) == p for i in range(len(parts)))


def owners_for(directory: str, rules: list[tuple[str, list[str]]]) -> list[str]:
    """The owners of the last rule that covers the directory: in CODEOWNERS the last match wins."""
    found: list[str] = []
    for pattern, owners in rules:
        if _covers(pattern, directory):
            found = owners
    return found
