from __future__ import annotations

from valxel_estate_mapper.gitutil import GitError, blobs, ls_tree, resolve_commit
from valxel_estate_mapper.inventory import find_components, inventory
from valxel_estate_mapper.planner import cache_key, is_test_path, plan_units

from .conftest import make_repo, write


def test_units_group_by_directory_and_skip_tests_vendor_generated(estate):
    repo = estate["platform"]
    entries = ls_tree(repo, resolve_commit(repo))
    units = plan_units("platform", entries)
    assert {(u.unit_id, u.language) for u in units} == {
        ("billing#python#1", "python"),
        ("gateway#go#1", "go"),
    }
    orders = plan_units("orders", ls_tree(estate["orders"], resolve_commit(estate["orders"])))
    assert [u.unit_id for u in orders] == ["orders/src/main/java/com/acme/orders#java#1"]
    assert len(orders[0].files) == 3  # the test file is left out


def test_token_budget_splits_a_directory(tmp_path):
    big = "x = 1\n" * 2000  # ~12k bytes, ~3k tokens each
    repo = make_repo(tmp_path, "r", {f"pkg/m{i}.py": big for i in range(5)})
    units = plan_units("r", ls_tree(repo, resolve_commit(repo)), token_budget=7000)
    assert [len(u.files) for u in units] == [2, 2, 1]
    assert [u.unit_id for u in units] == ["pkg#python#1", "pkg#python#2", "pkg#python#3"]


def test_cache_key_changes_only_with_the_code(tmp_path):
    repo = make_repo(tmp_path, "r", {"a/x.py": "x = 1\n", "b/y.py": "y = 1\n"})
    before = {u.unit_id: u.cache_key for u in plan_units("r", ls_tree(repo, resolve_commit(repo)))}
    write(repo, {"a/x.py": "x = 2\n"})
    after = {u.unit_id: u.cache_key for u in plan_units("r", ls_tree(repo, resolve_commit(repo)))}
    assert before["a#python#1"] != after["a#python#1"]
    assert before["b#python#1"] == after["b#python#1"]
    assert cache_key("r", "u", ["b", "a"]) == cache_key("r", "u", ["a", "b"])


def test_test_paths():
    assert is_test_path("src/test/java/AT.java")
    assert is_test_path("pkg/handler_test.go")
    assert is_test_path("web/app.spec.ts")
    assert is_test_path("tests/test_api.py")
    assert not is_test_path("src/main/java/Latest.java")
    assert not is_test_path("pkg/contest.go")


def test_inventory(estate):
    repo = estate["orders"]
    commit = resolve_commit(repo)
    entries = ls_tree(repo, commit)
    with blobs(repo) as reader:
        inv = inventory(repo, "orders", commit, entries, reader)
    assert inv.languages == {"java": 4}
    assert inv.build_tools == ["maven"]
    assert inv.ci == ["github-actions"]
    assert inv.deploy == ["docker"]
    assert inv.owners == ["@acme/orders-team", "@alice"]
    assert [(c.name, c.root, c.kind) for c in inv.components] == [("orders", "orders", "dockerfile")]

    platform = estate["platform"]
    pc = resolve_commit(platform)
    with blobs(platform) as reader:
        inv = inventory(platform, "platform", pc, ls_tree(platform, pc), reader)
    assert inv.deploy == ["docker", "kubernetes"]
    assert inv.owners == ["Dev One"]  # no CODEOWNERS: commit authors, by name only


def test_component_names_skip_generic_directories(tmp_path):
    repo = make_repo(
        tmp_path,
        "shop",
        {"Dockerfile": "FROM x\n", "src/cart/src/Dockerfile": "FROM x\n", "charts/shop/Chart.yaml": "name: shop\n"},
    )
    c = resolve_commit(repo)
    with blobs(repo) as reader:
        comps = find_components("shop", ls_tree(repo, c), reader)
    assert [(x.name, x.root, x.kind) for x in comps] == [
        ("shop", ".", "dockerfile"),
        ("shop", "charts/shop", "chart"),
        ("cart", "src/cart/src", "dockerfile"),
    ]


def test_git_input_is_checked(estate):
    import pytest

    with pytest.raises(GitError):
        resolve_commit(estate["orders"], "--upload-pack=evil")
    with pytest.raises(GitError):
        resolve_commit(estate["orders"], "no-such-branch")


def test_build_modules_are_components_when_nothing_else_marks_them(tmp_path):
    repo = make_repo(
        tmp_path,
        "petclinic",
        {
            "pom.xml": "<project/>\n",
            "customers-service/pom.xml": "<project/>\n",
            "vets-service/pom.xml": "<project/>\n",
            "web/package.json": "{}\n",
            "web/node_modules/x/package.json": "{}\n",
            "worker/Dockerfile": "FROM x\n",
            "worker/pom.xml": "<project/>\n",
        },
    )
    c = resolve_commit(repo)
    with blobs(repo) as reader:
        comps = find_components("petclinic", ls_tree(repo, c), reader)
    assert [(x.name, x.kind) for x in comps] == [
        ("customers-service", "build"),
        ("vets-service", "build"),
        ("web", "build"),
        ("worker", "dockerfile"),
    ]


def test_coverage_accounts_for_every_file(tmp_path):
    from valxel_estate_mapper.planner import coverage

    repo = make_repo(
        tmp_path,
        "r",
        {
            "app/main.py": "x = 1\n",
            "app/big.py": "x = 1\n" * 40_000,
            "app/empty.py": "",
            "tests/test_main.py": "def test(): pass\n",
            "vendor/lib.py": "y = 1\n",
            "db/schema.sql": "create table t (id int);\n",
            "ops/deploy.sh": "echo hi\n",
            "README.md": "# r\n",
        },
    )
    entries = ls_tree(repo, resolve_commit(repo))
    files = coverage(entries)
    assert files == {
        "mapped": 2,  # main.py, and schema.sql: SQL is read as code now
        "too large": 1,
        "empty": 1,
        "test": 1,
        "vendored or generated": 1,
        "unread code .sh": 1,
        "not code": 1,
    }
    assert sum(files.values()) == len(entries)
