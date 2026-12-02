"""Reinstalling every package after an upgrade works in any order.

app-nav owns the `attention_sources` schema. 2026.11v3 required `object_id`; the
current tree makes it optional, because a declared count has no provider
object. Packages that declare such a count write a row there at install. On a
box upgraded from 2026.11v3 whose app-nav has not been reinstalled yet, the
installed schema still demands `object_id`, and alphabetical order installs
app-nav last: seven packages answered 400 on the first pass and succeeded on a
second. An install must not fail on another package's stale schema.
"""

from __future__ import annotations

import io
import json
import subprocess
import tarfile
from pathlib import Path

import pytest

import object_package_baselines
import object_packages
import object_records

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS = "2026.11v3"
DECLARES_COUNTS = "app-finance"      # one of the packages that declares a count


@pytest.fixture
def old_nav_box(tmp_path):
    """A data dir whose app-nav is the previous release's."""
    archive = subprocess.run(
        ["git", "archive", PREVIOUS, "packages/app-nav"], cwd=ROOT, capture_output=True)
    if archive.returncode != 0:
        pytest.skip(f"{PREVIOUS} is not in this checkout")
    old = tmp_path / "old"
    old.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(old, filter="data")
    data = tmp_path / "data"
    result = object_packages.install_package(
        "app-nav", root=old / "packages", base_dir=data, allow_replace=True,
        object_roots=[data / "objects"])
    assert result["mode"] == "install"
    schema = json.loads((data / "schemas" / "attention_sources.json").read_text())
    object_field = next(f for f in schema["fields"] if f["name"] == "object_id")
    assert object_field.get("required") is True       # the old box really is old
    return data


def install(name, data):
    return object_packages.install_package(
        name, root=ROOT / "packages", base_dir=data, allow_replace=True,
        object_roots=[data / "objects"])


def test_a_package_installs_before_app_nav_is_refreshed(old_nav_box):
    result = install(DECLARES_COUNTS, old_nav_box)
    assert result["mode"] == "install"
    assert any("attention" in w and "app-nav" in w for w in result["warnings"])


def test_app_nav_then_registers_what_the_earlier_install_deferred(old_nav_box):
    install(DECLARES_COUNTS, old_nav_box)
    rows = {r["id"] for r in object_records.read_collection_records(
        "attention_sources", base_dir=old_nav_box)}
    declared = {e["id"] for e in object_package_baselines.load_baseline(
        DECLARES_COUNTS, base_dir=old_nav_box)["attention"]}
    assert declared and not (declared & rows)

    registered = install("app-nav", old_nav_box)["registered_for_others"]
    rows = {r["id"] for r in object_records.read_collection_records(
        "attention_sources", base_dir=old_nav_box)}
    assert declared <= rows
    assert any(item["package"] == DECLARES_COUNTS for item in registered)


def test_a_second_install_after_app_nav_needs_no_warning(old_nav_box):
    install(DECLARES_COUNTS, old_nav_box)
    install("app-nav", old_nav_box)
    again = install(DECLARES_COUNTS, old_nav_box)
    assert not [w for w in again["warnings"] if "attention" in w]


def test_a_real_validation_error_is_still_refused_when_the_schema_is_current(tmp_path):
    data = tmp_path / "data"
    install("app-nav", data)
    with pytest.raises(Exception):
        object_records.create_collection_record(
            "attention_sources", {"id": "bad", "label": "x", "severity": "no-such-level"},
            base_dir=data, actor="package:test")
