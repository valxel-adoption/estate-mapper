"""A domain reviews its own copy. Mapper never writes to the governance checkout."""

import yaml

from valxel_estate_mapper import catalog, cli
from valxel_estate_mapper.store import FileStore, InMemoryStore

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
    assert rule["label"] == "observed" and rule["commit"] == entry["commit"]
    assert rule["sources"][0]["path"] in rule["evidence"]
    original = rule["text"]
    rule.update(text="The limit only raises a warning", tests=[TEST, "gone.java"])
    current = tmp_path / "catalog.yaml"
    current.write_text(yaml.safe_dump(doc))
    before = current.read_bytes()
    for _ in range(2):
        assert cli.main([*args, "--current", str(current)]) == 0
        result = yaml.safe_load(capsys.readouterr().out)
        assert current.read_bytes() == before
        updated = result["components"][0]
        assert updated["rules"] == [rule]
        assert updated["observed_rules"][0]["text"] == original
        assert [c["status"] for c in updated["rule_test_checks"]] == ["present", "missing"]
        assert all(c["commit"] == entry["commit"] for c in updated["rule_test_checks"])
        current.write_text(yaml.safe_dump(result))
        before = current.read_bytes()
    # The saved file alone is sufficient to read both versions.
    root.rename(tmp_path / "offline")
    assert yaml.safe_load(current.read_text())["components"][0]["rules"][0]["text"] == rule["text"]


def test_legacy_correction_pinned_when_last_observation_disappears(estate):
    store = InMemoryStore()
    run(store, estate)
    snap = store.get_snapshot("orders")
    snap.test_paths = None
    store.put_snapshot(snap)
    old = {"id": "orders/orders", "commit": "original", "rules": [{"text": "Edited", "tests": [TEST]}]}
    existing = {"sales": {"domain": "sales", "components": [old]}}
    entry = catalog.draft(store, overrides=OWNERS, existing=existing)["catalogs"]["sales"]["components"][0]
    assert entry["rules"][0]["commit"] == "original"
    assert entry["rules"][0]["text"] == "Edited"
    assert entry["observed_rules"] == []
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
    assert entry["observed_rules"][0]["commit"] == "earlier"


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
