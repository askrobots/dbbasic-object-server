"""A setting is configured once, or it is configured invisibly.

app_settings is read by forty-odd objects, each through its own
`_setting(base, key)` helper that scans the collection and returns the
FIRST row whose key matches. Nothing stopped a second row with the same
key from being written, and when one was, it did not conflict and did not
warn -- it simply lost. The operator saw a saved setting that did nothing.

This shipped a wrong journal on the live box, which is why the invariant
moved from "every reader honours it" to "the write path enforces it":
`inventory.journal.inventory_account` held a stale verification value, a
correct one was added beside it, and the very next sale credited the
stale account. The entry balanced. It was still wrong.

Same shape as the provenance rule in hook_wallet_entries -- an invariant
honoured by N callers is an invariant that holds until the N+1th.
"""

import json
import pathlib

import pytest

from conftest import stage_collection

import object_records

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
SCHEMA = REPO_ROOT / "packages" / "app-settings" / "schemas" / "app_settings.json"


def setup_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    stage_collection(data_dir, "app-settings", "app_settings")
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    return data_dir


def setting(data_dir, record_id, key, value):
    return object_records.create_collection_record(
        "app_settings", {"id": record_id, "key": key, "value": value},
        base_dir=data_dir)


def test_a_first_setting_is_allowed(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    assert setting(data_dir, "s1", "a.b", "x")["key"] == "a.b"


def test_a_duplicate_key_is_refused_inside_the_write_lock(tmp_path, monkeypatch):
    """THE bug, in the shape it actually took: a stale account setting and
    a correct one beside it. `unique` is the whole guard now (the hook that
    also refused it ran before the lock and is gone), so it refuses for
    every writer, and the sentence says the second row would be ignored."""
    data_dir = setup_env(tmp_path, monkeypatch)
    setting(data_dir, "old", "inventory.journal.inventory_account", "acct-stale")

    with pytest.raises(object_records.UniqueConstraintError) as refused:
        setting(data_dir, "new", "inventory.journal.inventory_account", "acct-correct")
    assert refused.value.existing_id == "old"
    assert "silently ignored" in str(refused.value)
    assert [row["id"] for row in object_records.read_collection_records(
        "app_settings", base_dir=data_dir)] == ["old"]


def test_editing_the_row_that_owns_the_key_is_allowed(tmp_path, monkeypatch):
    """Changing a setting's value is the normal case and must not be
    mistaken for a collision with itself."""
    data_dir = setup_env(tmp_path, monkeypatch)
    setting(data_dir, "s1", "a.b", "x")
    object_records.update_collection_record("app_settings", "s1", {"value": "y"},
                                            base_dir=data_dir)


def test_a_different_key_is_never_blocked(tmp_path, monkeypatch):
    data_dir = setup_env(tmp_path, monkeypatch)
    setting(data_dir, "s1", "a.b", "x")
    setting(data_dir, "s2", "a.c", "x")


def test_the_schema_declares_the_key_unique_and_no_longer_a_hook():
    """The guard is a declaration, not a hook wired by name. A pre-write hook
    reads before the lock, so it could only ever be advisory here."""
    schema = json.loads(SCHEMA.read_text())
    assert [(rule["fields"], rule.get("scope", [])) for rule in schema["unique"]] == [(["key"], [])]
    assert "hooks" not in schema
    # No hook source ships; a stale __pycache__ left by an older checkout is not one.
    assert not list((REPO_ROOT / "packages" / "app-settings" / "objects").glob("hook/*.py"))
