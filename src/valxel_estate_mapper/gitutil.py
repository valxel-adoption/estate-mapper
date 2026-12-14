"""Reading a repo at a commit with plain git: no checkout, so the working tree never matters."""

from __future__ import annotations

import base64
import os
import re
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

_SHA = re.compile(r"^[0-9a-f]{40}$")
_REV = re.compile(r"^[A-Za-z0-9._/~^@{}-]{1,200}$")
_HTTPS_REPO = re.compile(r"^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._/-]+?(\.git)?$")


class GitError(RuntimeError):
    pass


def _git(repo: Path, *args: str, input: bytes | None = None) -> bytes:
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.quotepath=off", *args],
        input=input,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GitError(f"git {args[0]} failed: {proc.stderr.decode(errors='replace').strip()[:300]}")
    return proc.stdout


@dataclass(frozen=True)
class TreeEntry:
    path: str
    blob_sha: str
    size: int


def resolve_commit(repo: Path, rev: str = "HEAD") -> str:
    if not _REV.match(rev) or rev.startswith("-"):
        raise GitError(f"not a revision: {rev!r}")
    sha = _git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}").decode().strip()
    if not _SHA.match(sha):
        raise GitError(f"unexpected rev-parse output for {rev!r}")
    return sha


def ls_tree(repo: Path, commit: str) -> list[TreeEntry]:
    """Every blob at the commit, with its size. Submodules and symlinks are left out."""
    out = _git(repo, "ls-tree", "-r", "-l", "-z", commit)
    entries = []
    for record in out.split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        mode, kind, sha, size = meta.split()
        if kind != b"blob" or mode == b"120000":
            continue
        entries.append(TreeEntry(path.decode("utf-8", "replace"), sha.decode(), int(size)))
    return entries


class BlobReader:
    """Reads many blobs through one `git cat-file --batch` process."""

    def __init__(self, repo: Path):
        self._proc = subprocess.Popen(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def read(self, sha: str) -> bytes:
        if not _SHA.match(sha):
            raise GitError(f"not a blob sha: {sha!r}")
        assert self._proc.stdin and self._proc.stdout
        self._proc.stdin.write(sha.encode() + b"\n")
        self._proc.stdin.flush()
        header = self._proc.stdout.readline().split()
        if len(header) < 3 or header[1] != b"blob":
            raise GitError(f"blob {sha} not found")
        data = self._proc.stdout.read(int(header[2]))
        self._proc.stdout.read(1)  # trailing newline
        return data

    def close(self) -> None:
        if self._proc.stdin:
            self._proc.stdin.close()
        self._proc.wait(timeout=10)


@contextmanager
def blobs(repo: Path) -> Iterator[BlobReader]:
    reader = BlobReader(repo)
    try:
        yield reader
    finally:
        reader.close()


def top_authors(repo: Path, commit: str, limit: int = 3) -> list[str]:
    """Most frequent commit authors by name (no emails), for repos without CODEOWNERS."""
    try:
        out = _git(repo, "shortlog", "-sn", "--no-merges", commit).decode("utf-8", "replace")
    except GitError:
        return []
    names = [line.split("\t", 1)[1].strip() for line in out.splitlines() if "\t" in line]
    return names[:limit]


_SHA = re.compile(r"^[0-9a-f]{40}$")


def clone(url: str, dest: Path, rev: str | None = None, token: str | None = None) -> Path:
    """A shallow, blob-filtered clone of an https repo. Only https URLs are accepted. `token` (a
    read-only token the Valxel tool minted for this job and these repos) goes to git through its
    environment, never in the URL or on the command line, and is scrubbed from any error."""
    if not _HTTPS_REPO.match(url):
        raise GitError("only https repository URLs are accepted")
    if rev and (not _REV.match(rev) or rev.startswith("-")):
        raise GitError(f"not a revision: {rev!r}")
    if rev and _SHA.match(rev):
        # A commit isn't a branch or tag: fetch just that commit (GitHub and most hosts allow it).
        steps = [
            ["git", "init", "--quiet", str(dest)],
            ["git", "-C", str(dest), "fetch", "--quiet", "--filter=blob:none", "--depth", "1", "--", url, rev],
            ["git", "-C", str(dest), "checkout", "--quiet", "FETCH_HEAD"],
        ]
    else:
        args = ["git", "clone", "--quiet", "--filter=blob:none", "--depth", "1"]
        steps = [[*args, *(["--branch", rev] if rev else []), "--", url, str(dest)]]
    env = None
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env = {
            **os.environ,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        }
    for args in steps:
        proc = subprocess.run(args, capture_output=True, check=False, env=env)
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace")
            if token:
                err = err.replace(token, "***")
            raise GitError(f"clone failed: {err.strip()[:300]}")
    return dest


def tree_shas(repo: Path, commit: str, roots: list[str]) -> dict[str, str]:
    """The git tree of each directory at the commit: a fingerprint that changes exactly when
    something under the directory changes. "." is the whole repo."""
    out: dict[str, str] = {}
    listing = _git(repo, "ls-tree", "-d", "-r", "-z", commit)
    dirs: dict[str, str] = {}
    for record in listing.split(b"\0"):
        if record:
            meta, _, path = record.partition(b"\t")
            dirs[path.decode("utf-8", "replace")] = meta.split()[2].decode()
    for root in roots:
        if root in (".", ""):
            out[root] = _git(repo, "rev-parse", f"{commit}^{{tree}}").decode().strip()
        elif root in dirs:
            out[root] = dirs[root]
    return out


def trees_at(source: str, rev: str, roots: list[str], workdir: Path) -> dict[str, str]:
    """Directory fingerprints at a revision of a local repo or an https URL. For a URL, only trees
    are fetched (no file contents), at depth 1."""
    if not _REV.match(rev) or rev.startswith("-"):
        raise GitError(f"not a revision: {rev!r}")
    if not source.startswith("https://"):
        repo = Path(source)
        return tree_shas(repo, resolve_commit(repo, rev), roots)
    if not _HTTPS_REPO.match(source):
        raise GitError("only https repository URLs are accepted")
    dest = workdir / "trees"
    args = ["git", "clone", "--quiet", "--filter=blob:none", "--depth", "1", "--no-checkout", "--", source, str(dest)]
    proc = subprocess.run(args, capture_output=True, check=False, timeout=300)
    if proc.returncode != 0:
        raise GitError(f"clone failed: {proc.stderr.decode(errors='replace').strip()[:300]}")
    if rev != "HEAD":
        _git(dest, "fetch", "--quiet", "--filter=blob:none", "--depth", "1", "origin", rev)
        rev = "FETCH_HEAD"
    return tree_shas(dest, resolve_commit(dest, rev), roots)
