"""Map each reference estate at its pinned commit (parser facts only, no model) and compare the
graph with the approved one in tests/golden/<name>.json. A difference fails, and prints what was
added and removed; if the change is intended, rerun with --update and commit the new files.

    python scripts/golden.py                 # compare every estate
    python scripts/golden.py petclinic       # one estate
    python scripts/golden.py --update        # approve the current graphs
    python scripts/golden.py --local DIR     # use clones in DIR/<repo name> instead of cloning
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner, new_job
from valxel_estate_mapper.models import RepoScope
from valxel_estate_mapper.store import InMemoryStore

GOLDEN = Path(__file__).resolve().parent.parent / "tests" / "golden"


def graph_of(source: str, commit: str) -> dict:
    store = InMemoryStore()
    job = Runner(store, StubClient()).run(new_job([RepoScope(repo=source, commit=commit)]))
    if job.error:
        raise RuntimeError(job.error)
    g = store.get_estate()
    assert g is not None
    repo = g.components[0].repo if g.components else ""

    def short(x: str | None) -> str:
        """Names relative to the repo, so a local clone and a URL clone compare equal."""
        x = (x or "?").removeprefix(f"{repo}/")
        return "(repo)" if x in (repo, repo.rsplit("/", 1)[-1]) else x.replace(f"{repo}/", "(repo)/")

    return {
        "components": sorted(f"{short(f'{c.repo}/{c.component}')} ({c.role})" for c in g.components),
        "edges": sorted({f"{short(e.source)} -> {short(e.target)} [{e.kind.value}] {e.detail}" for e in g.edges}),
        "unresolved": sorted({f"{short(e.source)} [{e.kind.value}] {e.detail}" for e in g.unresolved_calls}),
        "shared_tables": {t: [short(c) for c in cs] for t, cs in sorted(g.shared_tables.items())},
        "procedures": sorted(
            {f"{short(f'{c.repo}/{c.component}')} {p.name}" for c in g.components for p in c.provides_procedures}
        ),
        "files": job.counts.files,
    }


def diff(old: dict, new: dict) -> list[str]:
    out = []
    for key in ("components", "edges", "unresolved", "procedures"):
        a, b = set(old.get(key, [])), set(new.get(key, []))
        out += [f"+ {key}: {x}" for x in sorted(b - a)] + [f"- {key}: {x}" for x in sorted(a - b)]
    if old.get("shared_tables") != new.get("shared_tables"):
        out.append(f"~ shared_tables: {old.get('shared_tables')} -> {new.get('shared_tables')}")
    if old.get("files") != new.get("files"):
        out.append(f"~ files: {old.get('files')} -> {new.get('files')}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("--local", help="directory of existing clones, named as the repo")
    args = ap.parse_args()
    estates = yaml.safe_load((GOLDEN / "estates.yaml").read_text())
    failed = False
    for e in estates:
        if args.names and e["name"] not in args.names:
            continue
        source = e["url"]
        if args.local:
            source = str(Path(args.local) / e["url"].rstrip("/").removesuffix(".git").rsplit("/", 1)[-1])
        new = graph_of(source, e["commit"])
        path = GOLDEN / f"{e['name']}.json"
        if args.update or not path.exists():
            path.write_text(json.dumps(new, indent=1) + "\n")
            print(f"{e['name']}: approved ({len(new['edges'])} edges, {len(new['unresolved'])} unresolved)")
            continue
        changes = diff(json.loads(path.read_text()), new)
        if changes:
            failed = True
            print(f"{e['name']}: the graph changed")
            print("\n".join(f"  {c}" for c in changes))
        else:
            print(f"{e['name']}: unchanged ({len(new['edges'])} edges)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
