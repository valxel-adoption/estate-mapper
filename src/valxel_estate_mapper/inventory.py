"""Discover's inventory: what a repo is made of, found from file names and a few small files, with
no model call. Components (what deploys on its own) come from Dockerfiles and Helm charts."""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from pathlib import Path

from .gitutil import BlobReader, TreeEntry, top_authors
from .models import Component, Evidence, RepoInventory
from .planner import is_skipped, language_of
from .workspace import bazel_components, codeowners_rules, describe, gradle_modules, owners_for

BUILD_FILES = {
    "pom.xml": "maven",
    "build.gradle": "gradle",
    "build.gradle.kts": "gradle",
    "package.json": "npm",
    "go.mod": "go-modules",
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "setup.py": "python",
    "Cargo.toml": "cargo",
    "*.csproj": "dotnet",
}
CI_MARKERS = {
    ".github/workflows/": "github-actions",
    ".gitlab-ci.yml": "gitlab-ci",
    "Jenkinsfile": "jenkins",
    "buildspec.yml": "codebuild",
    ".circleci/": "circleci",
    "azure-pipelines.yml": "azure-pipelines",
    "cloudbuild.yaml": "cloud-build",
}
_K8S_KIND = re.compile(rb"^kind:\s*(Deployment|StatefulSet|DaemonSet|CronJob|Job|Service)\s*$", re.M)
_CODEOWNERS = ("CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS")


def _build_tools(paths: list[str]) -> list[str]:
    found = set()
    for p in paths:
        name = posixpath.basename(p)
        if name in BUILD_FILES:
            found.add(BUILD_FILES[name])
        elif name.endswith(".csproj"):
            found.add("dotnet")
    return sorted(found)


def _ci(paths: list[str]) -> list[str]:
    found = set()
    for p in paths:
        for marker, name in CI_MARKERS.items():
            if (marker.endswith("/") and p.startswith(marker)) or posixpath.basename(p) == marker or p == marker:
                found.add(name)
    return sorted(found)


def _codeowners(entries: dict[str, TreeEntry], reader: BlobReader) -> list[tuple[str, list[str]]]:
    for candidate in _CODEOWNERS:
        if candidate in entries:
            return codeowners_rules(reader.read(entries[candidate].blob_sha).decode("utf-8", "replace"))
    return []


def _owners(rules: list[tuple[str, list[str]]]) -> list[str]:
    owners: list[str] = []
    for _, names in rules:
        owners += [n for n in names if n not in owners]
    return owners


GENERIC_DIRS = {"src", "app", "docker", "build", "deploy", "deployment", "server", "service", "main", "cmd"}


def _component_name(repo_name: str, directory: str) -> str:
    """The nearest directory name that says something: src/cartservice/src -> cartservice."""
    parts = [p for p in directory.split("/") if p and p != "."]
    while parts and parts[-1].lower() in GENERIC_DIRS:
        parts.pop()
    return parts[-1] if parts else repo_name


LEAF_BUILD_FILES = {
    "project.json",  # Nx
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "package.json",
    "go.mod",
    "pyproject.toml",
    "setup.py",
}


def _build_targets(
    repo_name: str, entries: list[TreeEntry], covered: set[str], extra_dirs: list[str] = ()
) -> list[Component]:
    """Build modules as components when nothing else marks them: the leaf directories holding a
    build file (a Maven or Gradle module, an npm package, a Go module). An aggregator with modules
    beneath it is not a component itself."""
    dirs: dict[str, str] = {}
    for e in entries:
        name = posixpath.basename(e.path)
        if (name in LEAF_BUILD_FILES or name.endswith(".csproj")) and not is_skipped(e.path):
            dirs.setdefault(posixpath.dirname(e.path) or ".", e.path)
    present = {posixpath.dirname(e.path) for e in entries}
    settings = "settings.gradle.kts" if any(e.path == "settings.gradle.kts" for e in entries) else "settings.gradle"
    for d in extra_dirs:  # modules a Gradle settings file includes without a build file of their own
        if d not in dirs and any(p == d or p.startswith(d + "/") for p in present):
            dirs[d] = settings
    leaves = [d for d in dirs if not any(o != d and (d == "." or o.startswith(d.rstrip("/") + "/")) for o in dirs)]
    out = []
    for d in sorted(leaves):
        if d == "." and covered:
            continue  # a root build file over services that already deploy on their own
        if any(d == c or d.startswith(c.rstrip("/") + "/") or c.startswith(d.rstrip("/") + "/") for c in covered):
            continue
        out.append(
            Component(
                repo=repo_name,
                name=_component_name(repo_name, d),
                root=d,
                kind="build",
                evidence=Evidence(path=dirs[d], line=1),
            )
        )
    return out


def find_components(repo_name: str, entries: list[TreeEntry], reader: BlobReader) -> list[Component]:
    """A Dockerfile or a Helm chart marks a component; so does a build module nothing else covers.
    Kubernetes manifests mark deploy targets only."""
    comps: dict[str, Component] = {}
    for e in entries:
        if is_skipped(e.path):
            continue
        name = posixpath.basename(e.path)
        directory = posixpath.dirname(e.path)
        if name == "Dockerfile" or name.startswith("Dockerfile."):
            key = directory or "."
            comps.setdefault(
                key,
                Component(
                    repo=repo_name,
                    name=_component_name(repo_name, directory),
                    root=key,
                    kind="dockerfile",
                    evidence=Evidence(path=e.path, line=1),
                ),
            )
        elif name == "Chart.yaml":
            key = f"chart:{directory}"
            comps.setdefault(
                key,
                Component(
                    repo=repo_name,
                    name=_component_name(repo_name, directory),
                    root=directory or ".",
                    kind="chart",
                    evidence=Evidence(path=e.path, line=1),
                ),
            )
    by_path = {e.path: e for e in entries}
    bazel = bazel_components(repo_name, entries, reader, _component_name)
    for b in bazel:
        comps.setdefault(b.root, b)
    covered = {c.root for c in comps.values() if c.kind in ("dockerfile", "bazel") and c.root != "."}
    found = list(comps.values()) + _build_targets(repo_name, entries, covered, gradle_modules(by_path, reader))
    return sorted(describe(repo_name, _unique_names(found), entries, reader), key=lambda c: (c.root, c.kind))


def _unique_names(components: list[Component]) -> list[Component]:
    """Two modules with the same directory name (libs/cart/state, libs/product/state) get their
    parent's name too (cart-state, product-state), as many levels as it takes to tell them apart.
    A Dockerfile and a chart for the same service keep one name."""
    by_name: dict[str, set[str]] = {}
    for c in components:
        if c.kind != "chart":  # a chart deploys a service that has its own name already
            by_name.setdefault(c.name, set()).add(c.root)
    out = []
    for c in components:
        if c.kind == "chart" or len(by_name.get(c.name, ())) <= 1:
            out.append(c)
            continue
        parts = [p for p in c.root.split("/") if p and p != "."]
        name = c.name
        for depth in range(2, len(parts) + 1):
            candidate = "-".join(parts[-depth:])
            others = [r for r in by_name[c.name] if r != c.root]
            if not any("-".join([p for p in r.split("/") if p][-depth:]) == candidate for r in others):
                name = candidate
                break
        out.append(c.model_copy(update={"name": name}))
    return out


def _deploy(entries: list[TreeEntry], reader: BlobReader) -> list[str]:
    found = set()
    for e in entries:
        name = posixpath.basename(e.path)
        if name == "Dockerfile" or name.startswith("Dockerfile."):
            found.add("docker")
        elif name == "Chart.yaml":
            found.add("helm")
        elif name in ("kustomization.yaml", "kustomization.yml"):
            found.add("kustomize")
        elif name == "skaffold.yaml":
            found.add("skaffold")
        elif name.endswith(".tf"):
            found.add("terraform")
        elif (
            name.endswith((".yaml", ".yml"))
            and e.size < 200_000
            and "kubernetes" not in found
            and _K8S_KIND.search(reader.read(e.blob_sha))
        ):
            found.add("kubernetes")
    return sorted(found)


def inventory(
    repo_path: Path, repo_name: str, commit: str, entries: list[TreeEntry], reader: BlobReader
) -> RepoInventory:
    paths = [e.path for e in entries]
    langs = Counter(lang for p in paths if not is_skipped(p) and (lang := language_of(p)))
    by_path = {e.path: e for e in entries}
    rules = _codeowners(by_path, reader)
    owners = _owners(rules) or top_authors(repo_path, commit)
    components = [
        c.model_copy(update={"owners": owners_for(c.root, rules) or owners})
        for c in find_components(repo_name, entries, reader)
    ]
    return RepoInventory(
        repo=repo_name,
        commit=commit,
        languages=dict(langs.most_common()),
        build_tools=_build_tools(paths),
        ci=_ci(paths),
        deploy=_deploy(entries, reader),
        owners=owners,
        components=components,
    )
