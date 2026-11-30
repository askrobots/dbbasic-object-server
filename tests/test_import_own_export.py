"""object_import accepts what object_import exports.

Found by simulation: `export` emits computed fields (a rollup like
redemptions_used, a formula like full_name) and `run` refused every row
carrying one ("field 'x' is computed and cannot be imported"); because the
refused parent rows never reached the run's known ids, every row in a
linked collection then failed its relation check too.  Computed fields are
now skipped with a note, and `"identity": true` in a collection's config
maps every source column to the same-named field, so an export is its own
valid input.
"""

import json
from pathlib import Path

import object_import
import object_records

PEOPLE = {"name": "people", "fields": [
    {"name": "id"},
    {"name": "first_name", "type": "text"},
    {"name": "last_name", "type": "text"},
    {"name": "full_name", "type": "computed", "formula": 'first_name + " " + last_name'},
    {"name": "note_count", "type": "computed",
     "rollup": {"collection": "notes", "fk_field": "person_id", "op": "count"}},
]}
NOTES = {"name": "notes", "fields": [
    {"name": "id"},
    {"name": "person_id", "relation": {"collection": "people", "display_field": "first_name"}},
    {"name": "body", "type": "text"},
]}


def _install(data_dir: Path):
    for schema in (PEOPLE, NOTES):
        path = data_dir / "schemas" / f"{schema['name']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(schema))


def _plan(tmp_path, exports):
    plan = {"order": ["people", "notes"], "collections": {
        name: {"input": str(path), "identity": True} for name, path in exports.items()}}
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return object_import.load_plan(path)


def test_a_collection_imports_its_own_export_and_linked_rows_follow(tmp_path):
    source = tmp_path / "source"
    _install(source)
    object_records.create_collection_record(
        "people", {"id": "p1", "first_name": "Ada", "last_name": "Lovelace"}, base_dir=source)
    object_records.create_collection_record(
        "notes", {"id": "n1", "person_id": "p1", "body": "hello"}, base_dir=source)
    exported = {}
    for name in ("people", "notes"):
        rows = object_import.export_collection(name, base_dir=source)
        exported[name] = tmp_path / f"{name}.json"
        exported[name].write_text(json.dumps(rows))
    # the export really does carry the computed columns
    assert "full_name" in json.loads(exported["people"].read_text())[0]

    target = tmp_path / "target"
    _install(target)
    reports = object_import.run_import(_plan(tmp_path, exported), base_dir=target,
                                       dry_run=False, actor="importer")

    by_name = {r.collection: r for r in reports}
    assert by_name["people"].errors == 0 and by_name["people"].created == 1
    assert by_name["notes"].errors == 0 and by_name["notes"].created == 1
    assert "full_name" in " ".join(by_name["people"].notes)
    assert "note_count" in " ".join(by_name["people"].notes)
    assert "notes" in by_name["people"].to_dict()
    # computed values are the target's own, derived, not the exported ones
    row = object_records.get_collection_record("people", "p1", base_dir=target)
    assert row["first_name"] == "Ada"
    assert row["full_name"] == "Ada Lovelace"


def test_an_explicit_mapping_to_a_computed_field_is_skipped_not_fatal(tmp_path):
    target = tmp_path / "target"
    _install(target)
    src = tmp_path / "people.json"
    src.write_text(json.dumps([{"Id": "p1", "First": "Ada", "Total": "9"}]))
    plan = {"order": ["people"], "collections": {"people": {
        "input": str(src), "mapping": {"Id": "id", "First": "first_name", "Total": "note_count"}}}}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    reports = object_import.run_import(object_import.load_plan(tmp_path / "plan.json"),
                                       base_dir=target, dry_run=True)
    assert reports[0].errors == 0
    assert any("note_count" in note for note in reports[0].notes)


def test_a_column_the_schema_does_not_have_is_still_an_error(tmp_path):
    target = tmp_path / "target"
    _install(target)
    src = tmp_path / "people.json"
    src.write_text(json.dumps([{"id": "p1", "first_name": "Ada", "nonsense": "x"}]))
    reports = object_import.run_import(
        _plan(tmp_path, {"people": src, "notes": src}), base_dir=target, dry_run=True)
    assert reports[0].errors == 1
    assert "nonsense" in " ".join(reports[0].rows[0].reasons)
