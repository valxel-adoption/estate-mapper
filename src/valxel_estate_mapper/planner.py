"""C1: plan units from a commit. Files are grouped by directory (a package) within a token budget,
and each unit gets a cache key from its blob hashes and the schema, prompt and parser versions, so a
re-run after a change redoes only the units whose code changed."""

from __future__ import annotations

import hashlib
import posixpath
import re
from collections import defaultdict
from collections.abc import Iterable

from . import PARSER_VERSION, PROMPT_VERSION, SCHEMA_VERSION
from .gitutil import TreeEntry
from .models import FileRef, Unit

# Source languages that become map units. Other files (proto, SQL, OpenAPI, manifests) feed parser
# facts and component detection instead.
SOURCE_EXTENSIONS = {
    ".java": "java",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".py": "python",
    ".go": "go",
    ".cs": "csharp",
    # PL/SQL and T-SQL: packages, procedures, functions, triggers, views and migrations
    ".sql": "sql",
    ".pls": "sql",
    ".plb": "sql",
    ".pks": "sql",
    ".pkb": "sql",
    ".pck": "sql",
    ".pkg": "sql",
    ".prc": "sql",
    ".fnc": "sql",
    ".trg": "sql",
    ".vw": "sql",
    ".tps": "sql",
    ".tpb": "sql",
}

SKIP_DIRS = {
    "node_modules",
    "vendor",
    "third_party",
    "third-party",
    "dist",
    "build",
    "target",
    "out",
    ".git",
    ".github",
    "__pycache__",
    ".venv",
    "venv",
    "coverage",
    "generated",
    "bin",  # .NET build output
    "obj",
}
TEST_DIRS = {"test", "tests", "__tests__", "spec", "testdata", "e2e", "it"}
GENERATED_SUFFIXES = (
    ".pb.go",
    "_pb2.py",
    "_pb2_grpc.py",
    ".pb.ts",
    "_grpc.pb.go",
    ".min.js",
    ".d.ts",
    ".gen.go",
    ".Designer.cs",
    ".g.cs",
    ".g.i.cs",
    ".AssemblyInfo.cs",
    ".AssemblyAttributes.cs",
)

# Code Estate Mapper can't map yet. Reported by extension so unread scripts, SQL and other languages
# show up in the job instead of vanishing with images and docs.
UNREAD_CODE = {
    ".sql",
    ".pls",
    ".pks",
    ".pkb",
    ".sh",
    ".bash",
    ".ksh",
    ".bat",
    ".cmd",
    ".ps1",
    ".pl",
    ".rb",
    ".php",
    ".cs",
    ".vb",
    ".kt",
    ".scala",
    ".groovy",
    ".c",
    ".cc",
    ".cpp",
    ".h",
    ".cbl",
    ".cob",
    ".cpy",
    ".jcl",
    ".rexx",
    ".tcl",
}

MAX_FILE_BYTES = 200_000
DEFAULT_TOKEN_BUDGET = 12_000


def language_of(path: str) -> str | None:
    return SOURCE_EXTENSIONS.get(posixpath.splitext(path)[1].lower())


_DOTNET_TEST_PROJECT = re.compile(r"\.(?:Unit|Integration|Functional|Acceptance)?Tests?$")


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    if any(p.lower() in TEST_DIRS or _DOTNET_TEST_PROJECT.search(p) for p in parts[:-1]):
        return True
    lower = name.lower()
    return (
        lower.startswith("test_")
        or lower.endswith(("_test.go", "_test.py"))
        or name.endswith(("Test.java", "Tests.java", "IT.java"))  # JUnit and Failsafe naming
        or name.endswith(("Test.cs", "Tests.cs"))
        or ".test." in lower
        or ".spec." in lower
    )


def is_skipped(path: str) -> bool:
    parts = path.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return True
    return path.endswith(GENERATED_SUFFIXES)


def estimate_tokens(size_bytes: int) -> int:
    return max(1, size_bytes // 4)


def cache_key(repo: str, unit_id: str, blob_shas: Iterable[str], salt: str = "") -> str:
    """`salt` changes when what the prompt carries for the unit changes (owners' lessons), so those
    units are mapped again and the rest are not."""
    h = hashlib.sha256()
    for part in (repo, unit_id, SCHEMA_VERSION, PROMPT_VERSION, PARSER_VERSION, salt, *sorted(blob_shas)):
        h.update(part.encode())
        h.update(b"\0")
    return h.hexdigest()


def skip_reason(e: TreeEntry, include_tests: bool = False) -> str | None:
    """Why a file is not mapped, or None when it is."""
    if not language_of(e.path):
        ext = posixpath.splitext(e.path)[1].lower()
        return f"unread code {ext}" if ext in UNREAD_CODE else "not code"
    if is_skipped(e.path):
        return "vendored or generated"
    if e.size == 0:
        return "empty"
    if e.size > MAX_FILE_BYTES:
        return "too large"
    if not include_tests and is_test_path(e.path):
        return "test"
    return None


def source_files(entries: Iterable[TreeEntry], include_tests: bool = False) -> list[FileRef]:
    return [
        FileRef(path=e.path, blob_sha=e.blob_sha, size=e.size, language=language_of(e.path))
        for e in entries
        if skip_reason(e, include_tests) is None
    ]


def coverage(entries: Iterable[TreeEntry], include_tests: bool = False) -> dict[str, int]:
    """Every file counted once: 'mapped', or the reason it was left out."""
    out: dict[str, int] = defaultdict(int)
    for e in entries:
        out[skip_reason(e, include_tests) or "mapped"] += 1
    return dict(out)


def plan_units(
    repo: str,
    entries: Iterable[TreeEntry],
    token_budget: int = DEFAULT_TOKEN_BUDGET,
    include_tests: bool = False,
    salt: str = "",
) -> list[Unit]:
    """Group source files into units: one directory and one language at a time, split when a
    directory's files exceed the token budget. A file larger than the budget is a unit on its own."""
    groups: dict[tuple[str, str], list[FileRef]] = defaultdict(list)
    for f in source_files(entries, include_tests):
        groups[(posixpath.dirname(f.path) or ".", f.language)].append(f)

    units: list[Unit] = []
    for (directory, lang), files in sorted(groups.items()):
        files.sort(key=lambda f: f.path)
        batches: list[list[FileRef]] = [[]]
        tokens = 0
        for f in files:
            t = estimate_tokens(f.size)
            if batches[-1] and tokens + t > token_budget:
                batches.append([])
                tokens = 0
            batches[-1].append(f)
            tokens += t
        for index, batch in enumerate(batches, start=1):
            unit_id = f"{directory}#{lang}#{index}"
            units.append(
                Unit(
                    repo=repo,
                    unit_id=unit_id,
                    language=lang,
                    files=batch,
                    est_tokens=sum(estimate_tokens(f.size) for f in batch),
                    cache_key=cache_key(repo, unit_id, (f.blob_sha for f in batch), salt),
                )
            )
    return units
