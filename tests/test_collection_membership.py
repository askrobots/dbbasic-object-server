"""get_schema asks "is this name a collection" without summarising every object.

`object_schemas.get_schema` used to answer that for a name with no schema file
by calling `object_collections.list_collections()`, which reads every object's
state file, lists its files and probes its logs. The server asks it on every
site-route request (`site_hosts`), so the question is now answered by
`object_collections.is_known_collection`. These tests hold the two answers
together: the old listing is the oracle, and nothing is cached, so every kind
of change on disk has to show on the very next call.
"""

import json
import os
from pathlib import Path

import pytest

import object_collections
import object_permission_store
import object_permissions
import object_schemas
import object_state


def write_source(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("def GET(request):\n    return {}\n")


def write_records(data_dir: Path, collection: str) -> Path:
    path = data_dir / "collections" / collection / "records.tsv"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("id\tname\nr1\tAda\n")
    return path


def write_schema(data_dir: Path, name: str) -> Path:
    path = data_dir / "schemas" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fields": [{"name": "id"}]}))
    return path


def save_rules(data_dir: Path, *collections: str) -> None:
    object_permission_store.save_policy(
        object_permissions.PermissionPolicy(
            access_mode="role_based",
            rules=tuple(
                object_permissions.PermissionRule.allow(
                    "registered", {object_permissions.READ}, collection=name
                )
                for name in collections
            )
            + (
                object_permissions.PermissionRule.allow(
                    "public", {object_permissions.EXECUTE}, object_id="site_home"
                ),
            ),
        ),
        base_dir=data_dir,
    )


def listed_names(data_dir: Path, root: Path) -> set[str]:
    """The oracle: the names the full listing reports."""
    return {
        item["name"]
        for item in object_collections.list_collections(base_dir=data_dir, roots=[root])
    }


def known(name: str, data_dir: Path, root: Path) -> bool:
    return object_collections.is_known_collection(name, base_dir=data_dir, roots=[root])


@pytest.fixture
def staged(tmp_path):
    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    write_source(root / "site" / "home.py")
    write_source(root / "action" / "nav_entries.py")
    write_source(root / "deep" / "er" / "thing.py")
    write_source(root / "rootlevel.py")
    write_source(root / "top_level_named.py")
    write_source(root / "users" / "42" / "deals.py")
    write_source(root / "users" / "42" / "pipeline_report.py")
    write_source(root / "_private" / "hidden.py")
    write_records(data_dir, "loose_rows")
    write_records(data_dir, "invoices")
    write_schema(data_dir, "invoices")
    write_schema(data_dir, "schema_only")
    save_rules(data_dir, "rule_only", "invoices")
    return data_dir, root


CANDIDATES = [
    "site", "action", "deep", "er", "deep_er", "rootlevel", "top", "top_level_named", "users", "u",
    "deals", "pipeline", "pipeline_report", "u_42_deals", "_private", "hidden", "loose_rows", "invoices",
    "schema_only", "rule_only", "site_hosts", "site_home", "nope", "Site", "LOOSE_ROWS", "Invoices",
    "RULE_ONLY", "schema_Only", "bad!name", "", "a" * 65, "records", "collections", "schemas",
]


def test_membership_agrees_with_the_full_listing_for_every_kind_of_name(staged):
    """One disagreement here is a request that used to work now answering
    404 (or the reverse). The mixed-case names matter on a case-insensitive
    filesystem, where a bare exists() check says yes to a name the listing
    spells differently."""
    data_dir, root = staged
    names = listed_names(data_dir, root)
    assert {"site", "action", "deep", "rootlevel", "top", "deals", "pipeline", "loose_rows",
            "invoices", "schema_only", "rule_only"} <= names

    for candidate in CANDIDATES:
        assert known(candidate, data_dir, root) is (candidate in names), candidate


def test_collection_names_is_the_listing_without_the_summaries(staged):
    data_dir, root = staged
    assert object_collections.collection_names(base_dir=data_dir, roots=[root]) == listed_names(data_dir, root)


def test_membership_with_nothing_on_disk(tmp_path):
    assert known("anything", tmp_path / "data", tmp_path / "objects") is False
    assert object_collections.collection_names(
        base_dir=tmp_path / "data", roots=[tmp_path / "objects"]
    ) == set()


def test_a_rule_added_or_removed_is_seen_by_the_next_call(staged):
    data_dir, root = staged
    assert known("fresh_rule", data_dir, root) is False
    save_rules(data_dir, "rule_only", "invoices", "fresh_rule")
    assert known("fresh_rule", data_dir, root) is True
    object_schemas.get_schema("fresh_rule", base_dir=data_dir, roots=[root])
    save_rules(data_dir, "invoices")
    assert known("fresh_rule", data_dir, root) is False
    assert known("rule_only", data_dir, root) is False
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("fresh_rule", base_dir=data_dir, roots=[root])


def test_a_policy_file_edited_by_hand_is_seen_by_the_next_call(staged):
    data_dir, root = staged
    policy_file = data_dir / "permissions" / "policy.json"
    assert known("rule_only", data_dir, root) is True
    text = policy_file.read_text()
    policy_file.write_text(text.replace("rule_only", "rule_wxyz"))  # same size, same instant
    assert known("rule_only", data_dir, root) is False
    assert known("rule_wxyz", data_dir, root) is True
    policy_file.unlink()
    assert known("rule_wxyz", data_dir, root) is False


def test_a_records_file_created_or_deleted_is_seen_by_the_next_call(staged):
    data_dir, root = staged
    assert known("just_rows", data_dir, root) is False
    path = write_records(data_dir, "just_rows")
    assert known("just_rows", data_dir, root) is True
    assert object_schemas.get_schema("just_rows", base_dir=data_dir, roots=[root])["source"] == "derived"
    path.unlink()
    assert known("just_rows", data_dir, root) is False
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("just_rows", base_dir=data_dir, roots=[root])


def test_an_object_file_created_or_deleted_is_seen_by_the_next_call(staged):
    """Installing a package's objects makes their category a collection;
    removing the last object of a category takes it away again."""
    data_dir, root = staged
    assert known("webhook", data_dir, root) is False
    write_source(root / "webhook" / "stripe.py")
    assert known("webhook", data_dir, root) is True
    assert object_schemas.get_schema("webhook", base_dir=data_dir, roots=[root])["source"] == "derived"
    (root / "webhook" / "stripe.py").unlink()
    assert known("webhook", data_dir, root) is False
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("webhook", base_dir=data_dir, roots=[root])

    write_source(root / "users" / "7" / "ledger_view.py")
    assert known("ledger", data_dir, root) is True
    (root / "users" / "7" / "ledger_view.py").unlink()
    assert known("ledger", data_dir, root) is False


def test_a_schema_file_created_or_deleted_is_seen_by_the_next_call(staged):
    data_dir, root = staged
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("late_schema", base_dir=data_dir, roots=[root])
    path = write_schema(data_dir, "late_schema")
    assert known("late_schema", data_dir, root) is True
    assert object_schemas.get_schema("late_schema", base_dir=data_dir, roots=[root])["source"] == "manual"
    path.unlink()
    assert known("late_schema", data_dir, root) is False
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("late_schema", base_dir=data_dir, roots=[root])


def test_a_dangling_schema_or_records_symlink_still_counts_as_the_listing_counts_it(staged):
    data_dir, root = staged
    os.symlink(data_dir / "missing-target.json", data_dir / "schemas" / "dangling.json")
    (data_dir / "collections" / "dangling_rows").mkdir()
    os.symlink(data_dir / "missing-target.tsv", data_dir / "collections" / "dangling_rows" / "records.tsv")
    names = listed_names(data_dir, root)
    for candidate in ("dangling", "dangling_rows"):
        assert known(candidate, data_dir, root) is (candidate in names), candidate


def test_the_listing_reports_a_dangling_records_symlink_on_every_python(staged):
    """A glob whose last part is a plain name asks exists() on Python 3.10-3.11
    and lexists() on 3.12+, so the listing and the lookup disagreed about a
    dangling records.tsv symlink on the older ones (red CI, invisible on a
    newer laptop). The listing must say lexists() everywhere, and a records
    file in a symlinked directory still counts."""
    data_dir, root = staged
    (data_dir / "collections" / "dangling_rows").mkdir()
    os.symlink(data_dir / "missing-target.tsv", data_dir / "collections" / "dangling_rows" / "records.tsv")
    real = data_dir / "elsewhere"
    real.mkdir()
    (real / "records.tsv").write_text("id\tname\nr1\tAda\n")
    os.symlink(real, data_dir / "collections" / "linked_rows")
    (data_dir / "collections" / "no_records").mkdir()
    (data_dir / "collections" / "a_plain_file").write_text("not a directory")
    names = object_collections._iter_record_collections(data_dir)
    assert "dangling_rows" in names and "linked_rows" in names
    assert "no_records" not in names and "a_plain_file" not in names
    assert names == sorted(names, key=lambda name: (data_dir / "collections" / name / "records.tsv").as_posix())


def test_get_schema_for_a_name_without_a_schema_reads_no_object_state(staged, monkeypatch):
    """The cost this replaces: one state-file read per installed object, on
    every site-route request. If get_schema goes back to the full listing
    this fails."""
    data_dir, root = staged

    def no_state_reads(*args, **kwargs):
        raise AssertionError("get_schema must not read object state")

    monkeypatch.setattr(object_state, "get_object_state", no_state_reads)
    monkeypatch.setattr(object_collections.object_state, "get_object_state", no_state_reads)

    assert object_schemas.get_schema("site", base_dir=data_dir, roots=[root])["source"] == "derived"
    assert object_schemas.get_schema("loose_rows", base_dir=data_dir, roots=[root])["source"] == "derived"
    assert object_schemas.get_schema("rule_only", base_dir=data_dir, roots=[root])["source"] == "derived"
    with pytest.raises(object_schemas.SchemaNotFoundError):
        object_schemas.get_schema("site_hosts", base_dir=data_dir, roots=[root])
    summaries = object_schemas.list_schemas(base_dir=data_dir, roots=[root])
    assert {item["name"] for item in summaries} == {
        "site", "action", "deep", "rootlevel", "top", "deals", "pipeline", "loose_rows", "invoices",
        "schema_only", "rule_only",
    }


def test_a_policy_file_that_cannot_be_parsed_still_fails_the_lookup(staged):
    """Fail closed: a name must not quietly become "known" or "unknown"
    while the policy cannot be read. The full listing raised here, for
    every name, whatever else made the name known."""
    data_dir, root = staged
    (data_dir / "permissions" / "policy.json").write_text("{ not json")
    for name in ("site", "loose_rows", "rule_only", "site_hosts"):
        with pytest.raises(ValueError, match="invalid JSON"):
            object_schemas.get_schema(name, base_dir=data_dir, roots=[root])
        with pytest.raises(ValueError, match="invalid JSON"):
            object_collections.is_known_collection(name, base_dir=data_dir, roots=[root])
    # A name with a schema file never consulted the policy, before or now.
    assert object_schemas.get_schema("invoices", base_dir=data_dir, roots=[root])["source"] == "manual"
