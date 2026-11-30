"""Nav entries and attention sources do not depend on install order.

Found by three simulated-organisation runs (a clinic, a nonprofit and a
shop): each installed its own package before app-nav, the install
succeeded with no warning, and the app had no menu entry and no
attention count. `nav` and `attention` had been reported `skipped` and
nothing ever wrote them afterwards; reinstalling in the "right" order was
the only fix, and nobody knew there was one.

Now installing app-nav registers what every installed package declared,
and an install whose own entries are skipped says so in `warnings`.
"""

import json
import shutil
from pathlib import Path

import pytest

import object_package_baselines
import object_packages
import object_records

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
APP = "app-invoices"          # declares nav "invoices" and attention "invoices_overdue"


@pytest.fixture()
def box(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    objects = tmp_path / "objects"
    objects.mkdir()

    def install(package_id, *, root=PACKAGES, **kwargs):
        return object_packages.install_package(
            package_id, root=root, base_dir=data, object_roots=[objects], **kwargs)

    install.data = data
    return install


def _rows(data, collection):
    return {row["id"]: row for row in object_records.read_collection_records(collection, base_dir=data)}


def _registered(data):
    return ({key: row["package"] for key, row in _rows(data, "nav_entries").items()},
            {key: row["package"] for key, row in _rows(data, "attention_sources").items()})


def test_a_package_installed_before_app_nav_is_registered_when_app_nav_arrives(box):
    first = box(APP)
    assert {item["status"] for item in first["nav"] + first["attention"]} == {"skipped"}
    nav = box("app-nav")

    entries, sources = _registered(box.data)
    assert entries["invoices"] == APP
    assert sources["invoices_overdue"] == APP
    assert {(item["package"], item["kind"], item["id"], item["status"])
            for item in nav["registered_for_others"]} == {
        (APP, "nav", "invoices", "written"),
        (APP, "attention", "invoices_overdue", "written"),
    }


def test_both_orders_end_with_the_same_registry(box, tmp_path):
    box(APP)
    box("app-nav")
    late = _registered(box.data)

    data = tmp_path / "other" / "data"
    objects = tmp_path / "other" / "objects"
    data.mkdir(parents=True)
    objects.mkdir()
    for package_id in ("app-nav", APP):
        object_packages.install_package(package_id, root=PACKAGES, base_dir=data,
                                        object_roots=[objects])
    assert _registered(data) == late


def test_an_install_whose_entries_are_skipped_says_so(box):
    """The silent part of the bug: a successful install, no warning."""
    result = box(APP)
    warning = " ".join(result["warnings"])
    assert "NOT registered" in warning and "app-nav" in warning
    box("app-nav")
    again = box(APP, allow_replace=True)
    assert not any("NOT registered" in text for text in again["warnings"])


def test_installing_app_nav_writes_only_missing_rows(box):
    """It cannot undo an operator's choice or settle a collision: a row
    that exists is left exactly as it is."""
    box("app-nav")
    box(APP)
    object_records.update_collection_record(
        "nav_entries", "invoices", {"operator_hidden": "true", "label": "Bills"},
        base_dir=box.data, actor="test")
    result = box("app-nav", allow_replace=True)
    assert result["registered_for_others"] == []
    row = _rows(box.data, "nav_entries")["invoices"]
    assert (row["operator_hidden"], row["label"]) == ("true", "Bills")


def test_an_older_baseline_is_registered_from_the_installed_versions_manifest(box, tmp_path):
    """A box installed before baselines recorded declarations: the manifest
    is used only when it is the version installed, and otherwise the
    package is named rather than skipped in silence."""
    root = tmp_path / "packages"
    shutil.copytree(PACKAGES / APP, root / APP)
    shutil.copytree(PACKAGES / "app-nav", root / "app-nav")
    box(APP, root=root)
    path = object_package_baselines.baseline_path(APP, base_dir=box.data)
    baseline = json.loads(path.read_text())
    baseline.pop("nav")
    baseline.pop("attention")
    path.write_text(json.dumps(baseline))

    manifest = root / APP / "dbbasic-package.json"
    shipped = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**shipped, "version": "99.0.0"}))
    result = box("app-nav", root=root)
    assert "invoices" not in _rows(box.data, "nav_entries")
    assert any(text.startswith(f"{APP}:") for text in result["warnings"])

    manifest.write_text(json.dumps(shipped))
    box("app-nav", root=root, allow_replace=True)
    assert _rows(box.data, "nav_entries")["invoices"]["package"] == APP
