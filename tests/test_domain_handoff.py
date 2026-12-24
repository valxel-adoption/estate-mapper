"""A domain reviews its own copy. Mapper never writes to the governance checkout."""

import yaml

from valxel_estate_mapper import catalog, cli
from valxel_estate_mapper.extract import StubClient
from valxel_estate_mapper.jobs import Runner
from valxel_estate_mapper.store import FileStore, InMemoryStore

from .conftest import write
from .test_adoption_next import RulesClient, run

TEST = "orders/src/test/java/com/acme/orders/OrderControllerTest.java"
OWNERS = {"orders/orders": "sales"}


def test_offline_handoff_preserves_correction_and_checks_only_named_tests(tmp_path, estate, capsys):
    root = tmp_path / "mapped"
    run(FileStore(root), estate, RulesClient())
    owners = tmp_path / "owners.yaml"
    owners.write_text(yaml.safe_dump(OWNERS))
    args = ["handoff", "sales", "--store", str(root), "--overrides", str(owners)]
    assert cli.main([*args, "--initial"]) == 0
    doc = yaml.safe_load(capsys.readouterr().out)
    assert [c["id"] for c in doc["components"]] == ["orders/orders"]
    entry = doc["components"][0]
    rule = entry["rules"][0]
    assert rule["label"] == "observed" and entry["commit"]
    assert "OrderController.java:" in rule["evidence"]
    original = rule["text"]
    rule.update(text="The limit only raises a warning", tests=[TEST, "gone.java"])
    entry["rules"].append({"text": "Owner wrote this one from scratch"})
    current = tmp_path / "catalog.yaml"
    current.write_text(yaml.safe_dump(doc))
    before = current.read_bytes()
    for _ in range(2):
        assert cli.main([*args, "--current", str(current)]) == 0
        result = yaml.safe_load(capsys.readouterr().out)
        assert current.read_bytes() == before
        updated = result["components"][0]
        assert updated["rules"] == [
            {"origin": "owner", "text": rule["text"], "tests": [TEST, "gone.java"]},
            {"origin": "owner", "text": "Owner wrote this one from scratch"},
        ]
        assert updated["observed_rules"][0]["label"] == "observed"
        assert "OrderController.java:" in updated["observed_rules"][0]["evidence"]
        assert updated["observed_rules"][0]["text"] == original
        assert [c["status"] for c in updated["rule_test_checks"]] == ["present", "missing"]
        assert all(c["commit"] == entry["commit"] for c in updated["rule_test_checks"])
        current.write_text(yaml.safe_dump(result))
        before = current.read_bytes()
    # The saved file alone is sufficient to read both versions.
    root.rename(tmp_path / "offline")
    assert yaml.safe_load(current.read_text())["components"][0]["rules"][0]["text"] == rule["text"]


def test_legacy_correction_has_no_invented_evidence(estate):
    store = InMemoryStore()
    run(store, estate)
    snap = store.get_snapshot("orders")
    snap.repo_paths = None
    store.put_snapshot(snap)
    old = {"id": "orders/orders", "commit": "original", "rules": [{"text": "Edited", "tests": [TEST]}]}
    existing = {"sales": {"domain": "sales", "components": [old]}}
    entry = catalog.draft(store, overrides=OWNERS, existing=existing)["catalogs"]["sales"]["components"][0]
    assert entry["rules"] == old["rules"]
    assert entry["unattributed_rules"] == ["Edited"]
    assert entry["rule_test_checks"][0]["status"] == "unknown"


def test_partial_mapping_uses_component_revision_and_does_not_restore_deleted_rules(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    snap = store.get_snapshot("orders")
    snap.component_commits["orders"] = "earlier"
    store.put_snapshot(snap)
    old = {"sales": {"components": [{"id": "orders/orders", "rules": []}]}}
    entry = catalog.draft(store, overrides=OWNERS, existing=old)["catalogs"]["sales"]["components"][0]
    assert entry["rules"] == []
    assert entry["observed_rules"][0]["label"] == "observed" and entry["commit"] == "earlier"


def test_handoff_rejects_wrong_domain_and_inferred_ownership(tmp_path, estate, capsys):
    run(FileStore(tmp_path / "store"), estate)
    owners = tmp_path / "owners.yaml"
    owners.write_text(yaml.safe_dump({"orders": "sales"}))
    args = ["handoff", "sales", "--store", str(tmp_path / "store"), "--overrides", str(owners)]
    assert cli.main([*args, "--initial"]) == 1
    assert "explicit assignment" in capsys.readouterr().err
    owners.write_text(yaml.safe_dump(OWNERS))
    current = tmp_path / "other.yaml"
    current.write_text("domain: other")
    assert cli.main([*args, "--current", str(current)]) == 1
    captured = capsys.readouterr()
    assert not captured.out and "requested domain" in captured.err


def test_three_way_rule_changes_and_unrelated_commit(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    first = catalog.draft(store, overrides=OWNERS)["catalogs"]
    old = first["sales"]["components"][0]
    old["status"] = "approved"
    write(estate["orders"], {"NOTES.md": "No rule change"})
    run(store, estate, RulesClient())
    second = catalog.draft(store, overrides=OWNERS, existing=first)["catalogs"]
    same = second["sales"]["components"][0]
    assert same["commit"] != old["commit"] and same["status"] == "approved"
    assert "observed_rules" not in same and "changes" not in same

    observed = next(c for c in store.get_estate().components if c.repo == "orders")
    observed.rules[0].evidence[0].line += 2
    moved = catalog.draft(store, overrides=OWNERS, existing=second)["catalogs"]["sales"]["components"][0]
    assert moved["status"] == "approved" and "observed_rules" not in moved
    assert moved["rules"][0]["evidence"] != same["rules"][0]["evidence"]
    observed.rules[0].text = "orders now accepted"
    changed = catalog.draft(store, overrides=OWNERS, existing=second)["catalogs"]["sales"]["components"][0]
    assert changed["status"] == "changed"
    assert changed["changes"] == ["+ rule: orders now accepted", "- rule: orders over the limit are refused"]
    assert changed["rules"][0]["text"] == "orders now accepted"
    assert "observed_rules" not in changed
    same["rules"][0]["text"] = "owner correction"
    corrected = catalog.draft(store, overrides=OWNERS, existing=second)["catalogs"]["sales"]["components"][0]
    assert corrected["rules"] == [{"text": "owner correction", "origin": "owner"}, *changed["rules"]]
    assert "observed_rules" not in corrected
    assert corrected["changes"] == changed["changes"] and corrected["status"] == "changed"


def test_blank_rules_and_tests_do_not_block_other_domains(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    prior = catalog.draft(store, overrides=OWNERS)["catalogs"]
    prior["sales"]["components"][0]["rules"] = None
    prior["unassigned"]["components"][0]["rules"] = [{"text": "owner note", "tests": None}]
    result = catalog.draft(store, overrides=OWNERS, existing=prior)["catalogs"]
    assert result["sales"]["components"][0]["rules"] == []
    assert result["sales"]["components"][0]["observed_rules"]
    assert "rule_test_checks" not in result["unassigned"]["components"][0]


def test_file_presence_includes_sibling_components_and_feature_files(estate):
    store = InMemoryStore()
    paths = ["orders-it/src/test/LimitIT.java", "acceptance/limit.feature"]
    write(estate["orders"], {paths[0]: "class LimitIT {}", paths[1]: "Feature: limits"})
    run(store, estate, RulesClient())
    prior = {"sales": {"components": [{"id": "orders/orders", "rules": [{"text": "Limit", "tests": paths}]}]}}
    result = catalog.draft(store, overrides=OWNERS, existing=prior)["catalogs"]["sales"]
    assert [c["status"] for c in result["components"][0]["rule_test_checks"]] == ["present", "present"]


def test_handoff_last_removal_and_unknown_assignment(tmp_path, estate, capsys):
    root = tmp_path / "store"
    store = FileStore(root)
    run(store, estate)
    current = tmp_path / "current.yaml"
    current.write_text(yaml.safe_dump(catalog.draft(store, overrides=OWNERS)["catalogs"]["sales"]))
    owners = tmp_path / "owners.yaml"
    owners.write_text(yaml.safe_dump(OWNERS))

    assert Runner(store, StubClient()).forget("orders")
    args = ["handoff", "sales", "--store", str(root), "--overrides", str(owners), "--current", str(current)]
    assert cli.main(args) == 0
    assert yaml.safe_load(capsys.readouterr().out)["components"][0]["status"] == "removed"
    owners.write_text(yaml.safe_dump({**OWNERS, "missing/unknown": "sales"}))
    assert cli.main(args) == 1
    assert "missing/unknown" in capsys.readouterr().err


def test_transfer_warns_both_domains_without_copying_owner_text(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    prior = catalog.draft(store, overrides=OWNERS)["catalogs"]
    prior["sales"]["components"][0]["rules"][0]["text"] = "Private correction"
    result = catalog.draft(store, overrides={"orders/orders": "billing"}, existing=prior)["catalogs"]
    gone = result["sales"]["components"][0]
    assert gone["status"] == "removed" and "billing" in gone["changes"][0]
    assert gone["rules"] == [{"origin": "owner", "text": "Private correction"}]
    assert "sales" in result["billing"]["components"][0]["handoff_warning"]
    assert "Private correction" not in str(result["billing"])


def test_large_catalog_keeps_all_rules_and_only_repeats_disputed_observations(estate):
    store = InMemoryStore()
    run(store, estate, RulesClient())
    summary = next(c for c in store.get_estate().components if c.repo == "orders")
    summary.rules = [
        summary.rules[0].model_copy(update={"text": f"Orders over limit {i} are refused"}) for i in range(50)
    ]
    first = catalog.draft(store, overrides=OWNERS)["catalogs"]
    entry = first["sales"]["components"][0]
    assert len(entry["rules"]) == 50
    entry["rules"][0]["text"] = "Warnings only"
    updated = catalog.draft(store, overrides=OWNERS, existing=first)["catalogs"]["sales"]
    assert len(updated["components"][0]["observed_rules"]) == 1
    assert len(yaml.safe_dump(updated)) < 20000


def mapped_rules(*texts, revision="a"):
    return {
        "id": "orders/orders",
        "commit": revision,
        "rule_base": list(texts),
        "rules": [{"text": t, "label": "observed", "evidence": f"{revision}.java:1"} for t in texts],
    }


def test_edit_one_rule_while_another_changes_twice():
    previous = mapped_rules("Limit is 100", "Refunds need a manager")
    previous["rules"][0]["text"] = "Limit only warns"
    for wording in ("A manager must approve refunds", "Refunds need no approval"):
        current = mapped_rules("Limit is 100", wording)
        previous = catalog._merge(current, previous)
        assert previous["rules"] == [{"text": "Limit only warns", "origin": "owner"}, current["rules"][1]]
        assert previous["observed_rules"] == [current["rules"][0]]


def test_test_link_does_not_transfer_authorship_or_follow_rewording():
    previous = mapped_rules("Limit is 100")
    previous["rules"][0]["tests"] = [TEST]
    same = catalog._merge(mapped_rules("Limit is 100", revision="b"), previous)
    assert same["rules"][0]["tests"] == [TEST]
    assert same["rules"][0]["evidence"] == "b.java:1"
    for revision in ("c", "d"):
        current = mapped_rules("Limit is 200", revision=revision)
        same = catalog._merge(current, same)
        assert same["rules"] == current["rules"]
        assert same["previously_observed"] == [
            {"text": "Limit is 100", "tests": [TEST], "label": "observed", "commit": "b", "evidence": "b.java:1"}
        ]


def test_legacy_matching_and_unknown_authorship_survive_multiple_remaps():
    unknown = {"text": "Legacy wording", "evidence": "before.java:7"}
    previous = {"id": "orders/orders", "rules": [{"text": "Match", "evidence": "before.java:1"}, unknown]}
    for revision in ("a", "b"):
        current = mapped_rules("Match", revision=revision)
        previous = catalog._merge(current, previous)
        assert previous["rules"] == [current["rules"][0], unknown]
        assert "observed_rules" not in previous


def test_deleted_rule_stays_deleted_while_new_observations_arrive():
    old = mapped_rules("Deleted", "Original")
    old["rules"].pop(0)
    for revision in ("b", "c"):
        new = mapped_rules("Deleted", "Original", "New", revision=revision)
        old = catalog._merge(new, old)
        assert old["rules"] == new["rules"][1:]
        assert old["observed_rules"] == new["rules"][:1]


def test_owner_note_stays_with_old_evidence_after_rewording():
    previous = mapped_rules("Limit is 100", "Unannotated")
    previous["rules"][0]["note"] = "Ask legal before changing"
    merged = previous
    for revision in ("b", "c"):
        current = mapped_rules("Limit is 200", revision=revision)
        merged = catalog._merge(current, merged)
        assert merged["rules"] == current["rules"]
        assert merged["previously_observed"] == [{"commit": "a", **previous["rules"][0]}]
