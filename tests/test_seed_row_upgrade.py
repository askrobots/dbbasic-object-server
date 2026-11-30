"""A shipped seed row can be improved by a later package version.

Seed rows merge by id, so a row already on a box was never touched, and a
new id on the same route collided with the old row. These tests pin the
rule that replaced that: per column, a row an operator did not edit is
refreshed to the new version's value; an edited column is kept and
reported; a box installed before rows were tracked can adopt but never
replace. The failure each guards is an operator's edit silently lost, or a
shipped improvement silently never arriving.
"""

import json

import pytest

import object_package_baselines
import object_packages
import object_records

HEADER = "id\ttitle\tblocks\tcreated_at\n"


def seed(blocks, title="Notes"):
    return HEADER + f"view_notes\t{title}\t{blocks}\t2026-01-01T00:00:00\n"


MANIFEST = {"id": "seeded-views", "name": "Seeded views", "version": "0.1.0",
            "schemas": [{"collection": "views", "path": "schemas/views.json"}],
            "seed": [{"collection": "views", "path": "seed/views.tsv"}]}
SCHEMA = {"name": "views", "fields": [{"name": "id"}, {"name": "title"},
                                      {"name": "blocks"}, {"name": "created_at"}]}


@pytest.fixture
def box(tmp_path):
    root = tmp_path / "packages"
    data = tmp_path / "data"
    pkg = root / "seeded-views"
    (pkg / "schemas").mkdir(parents=True)
    (pkg / "seed").mkdir()
    (pkg / "schemas" / "views.json").write_text(json.dumps(SCHEMA))

    class Box:
        def ship(self, version, blocks, title="Notes"):
            (pkg / object_packages.MANIFEST_FILE).write_text(
                json.dumps({**MANIFEST, "version": version}))
            (pkg / "seed" / "views.tsv").write_text(seed(blocks, title))
            return object_packages.install_package(
                "seeded-views", root=root, base_dir=data, allow_replace=True)

        def row(self):
            rows = object_records.read_collection_records("views", base_dir=data)
            return next(r for r in rows if r["id"] == "view_notes")

        def edit(self, **changes):
            object_records.update_collection_record(
                "views", "view_notes", changes, base_dir=data, actor="operator")

        def forget_rows(self):
            baseline = object_package_baselines.load_baseline("seeded-views", base_dir=data)
            baseline.pop("seed_rows")
            (data / "package_baselines" / "seeded-views.json").write_text(json.dumps(baseline))

    return Box()


def test_an_unedited_row_is_refreshed_when_the_package_changes_it(box):
    box.ship("0.1.0", '[{"kind":"list"}]')
    result = box.ship("0.2.0", '[{"kind":"list","subtitle_field":"owner"}]')

    assert box.row()["blocks"] == '[{"kind":"list","subtitle_field":"owner"}]'
    entry = result["seed"][0]
    assert entry["replaced"] == ["view_notes"]
    assert entry["status"] == "merged"
    assert "kept" not in entry and result["warnings"] == []


def test_an_edited_column_is_kept_and_reported_never_overwritten(box):
    box.ship("0.1.0", '[{"kind":"list"}]')
    box.edit(blocks='[{"kind":"list","title_field":"mine"}]')
    result = box.ship("0.2.0", '[{"kind":"list","subtitle_field":"owner"}]')

    assert box.row()["blocks"] == '[{"kind":"list","title_field":"mine"}]'
    entry = result["seed"][0]
    assert "replaced" not in entry
    assert entry["kept"] == [{"id": "view_notes", "reason": "edited", "columns": ["blocks"]}]
    assert any("view_notes (edited: blocks)" in w for w in result["warnings"])


def test_columns_are_decided_one_by_one(box):
    """The operator retitled the page; the package improved its blocks. Both
    survive: the retitle is theirs, the blocks are not."""
    box.ship("0.1.0", '[{"kind":"list"}]')
    box.edit(title="My notes")
    result = box.ship("0.2.0", '[{"kind":"list","subtitle_field":"owner"}]', title="Notes v2")

    row = box.row()
    assert row["blocks"] == '[{"kind":"list","subtitle_field":"owner"}]'
    assert row["title"] == "My notes"
    assert result["seed"][0]["replaced"] == ["view_notes"]
    assert result["seed"][0]["kept"][0]["columns"] == ["title"]


def test_an_edit_to_a_column_the_package_did_not_change_is_not_news(box):
    box.ship("0.1.0", '[{"kind":"list"}]')
    box.edit(title="My notes")
    result = box.ship("0.2.0", '[{"kind":"list"}]')

    assert box.row()["title"] == "My notes"
    assert "kept" not in result["seed"][0] and result["warnings"] == []
    assert result["seed"][0]["status"] == "skipped"


def test_a_row_the_package_did_not_change_is_not_rewritten_on_reinstall(box):
    box.ship("0.1.0", '[{"kind":"list"}]')
    before = box.row()
    result = box.ship("0.1.1", '[{"kind":"list"}]')
    assert box.row() == before
    assert result["seed"][0]["status"] == "skipped"


def test_a_box_installed_before_rows_were_tracked_adopts_but_never_replaces(box):
    """Without a baseline an edit and an old default look the same, so a
    differing row is kept and reported; an identical one is adopted, and
    from then on upgrades work."""
    box.ship("0.1.0", '[{"kind":"list"}]')
    box.forget_rows()
    result = box.ship("0.2.0", '[{"kind":"list","subtitle_field":"owner"}]')
    assert box.row()["blocks"] == '[{"kind":"list"}]'
    assert result["seed"][0]["kept"][0]["reason"] == "no baseline"

    # The operator takes the new value by hand; the next version then flows.
    box.edit(blocks='[{"kind":"list","subtitle_field":"owner"}]')
    box.ship("0.3.0", '[{"kind":"list","subtitle_field":"owner"}]')
    result = box.ship("0.4.0", '[{"kind":"list","subtitle_field":"owner","sort":true}]')
    assert box.row()["blocks"].endswith('"sort":true}]')
    assert result["seed"][0]["replaced"] == ["view_notes"]


def test_a_row_the_collection_refuses_to_update_is_kept_not_fatal(box, monkeypatch):
    box.ship("0.1.0", '[{"kind":"list"}]')

    def refuse(*args, **kwargs):
        raise ValueError("no")

    monkeypatch.setattr(object_records, "update_collection_record", refuse)
    result = box.ship("0.2.0", '[{"kind":"list","sort":true}]')
    assert result["seed"][0]["kept"][0]["reason"] == "refused: invalid_record"
    assert box.row()["blocks"] == '[{"kind":"list"}]'
