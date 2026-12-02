"""Backup problems reach the home screen's attention band, loudly and for
admins only, and the /backups page shows the detail.

The provider is the half that makes somebody read the status: a backup
that stopped running looks exactly like one that is running until the day
it is needed.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import object_attention
import object_backup_schedule as sched
import object_records

PACKAGE = Path(__file__).resolve().parents[1] / "packages" / "system-dashboard"


def _load(name):
    path = PACKAGE / "objects" / "system" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_test_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def box(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    dest = tmp_path / "offsite"
    dest.mkdir()
    (objects_dir / "site").mkdir(parents=True)
    (objects_dir / "site" / "home.py").write_text("def GET(request):\n    return {}\n")
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "notes.json").write_text(json.dumps(
        {"name": "notes", "fields": [{"name": "id", "type": "string"}]}))
    object_records.create_collection_record("notes", {"id": "n1"}, base_dir=data_dir)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    return {"objects": objects_dir, "data": data_dir, "dest": dest}


def test_the_provider_reads_zero_while_backups_are_off(box, monkeypatch):
    monkeypatch.delenv(sched.DESTINATION_ENV, raising=False)
    assert _load("backup_attention").COUNT({}) == {"count": 0}


def test_the_provider_counts_problems_and_names_the_first(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    answer = _load("backup_attention").COUNT({})
    assert answer["count"] >= 2 and "no backup has completed yet" in answer["detail"]

    sched.run_backup(box["data"], objects_dir=box["objects"])
    assert _load("backup_attention").COUNT({}) == {"count": 0}

    snapshot = sched.list_snapshots(box["dest"])[0]
    (snapshot / "objects" / "site" / "home.py").write_text("tampered\n")
    sched.run_restore_test(box["data"], objects_dir=box["objects"])
    answer = _load("backup_attention").COUNT({})
    assert answer["count"] == 1 and "restore test" in answer["detail"]


def _source():
    manifest = json.loads((PACKAGE / "dbbasic-package.json").read_text())
    return next(e for e in manifest["attention"] if e["id"] == "backup_problems")


def test_the_declaration_is_urgent_and_names_no_reads():
    entry = _source()
    assert entry["severity"] == "urgent"
    assert entry["object_id"] == "system_backup_attention"
    assert "reads" not in entry


def test_only_an_admin_is_shown_the_count(tmp_path):
    """No `reads` means admins only (object_attention.provider_shown_to)."""
    source = {"id": "backup_problems", "reads": ""}
    member = SimpleNamespace(is_admin=False, signed_in=True,
                             reads_every_row=lambda name: True)
    admin = SimpleNamespace(is_admin=True, signed_in=True,
                            reads_every_row=lambda name: True)
    assert object_attention.provider_shown_to(member, source, base_dir=tmp_path) is False
    assert object_attention.provider_shown_to(admin, source, base_dir=tmp_path) is True


def test_the_page_shows_nothing_to_a_non_admin(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    page = _load("backups")
    body = page.GET({"_identity": {"user_id": "u1", "roles": ["member"]}})["body"]
    assert "needs an admin role" in body and str(box["dest"]) not in body
    body = page.GET({})["body"]
    assert "Sign in" in body


def test_the_page_says_off_in_words(box, monkeypatch):
    monkeypatch.delenv(sched.DESTINATION_ENV, raising=False)
    body = _load("backups").GET({"_identity": {"user_id": "a", "roles": ["admin"]}})["body"]
    assert "<strong>off</strong>" in body and sched.DESTINATION_ENV in body


def test_the_page_shows_a_failure_as_a_failure(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    sched.run_backup(box["data"], objects_dir=box["objects"])
    page = _load("backups")
    admin = {"_identity": {"user_id": "a", "roles": ["admin"]}}
    assert "Healthy." in page.GET(admin)["body"]
    snapshot = sched.list_snapshots(box["dest"])[0]
    (snapshot / "objects" / "site" / "home.py").write_text("tampered\n")
    sched.run_restore_test(box["data"], objects_dir=box["objects"])
    body = page.GET(admin)["body"]
    assert "Needs attention." in body and "FAILED" in body and "Healthy." not in body


def test_the_route_and_execute_rule_are_seeded():
    routes = (PACKAGE / "seed" / "site_routes.tsv").read_text()
    assert "route_backups\t/backups\tsystem_backups" in routes
    rules = json.loads((PACKAGE / "permissions" / "rules.json").read_text())["rules"]
    assert any(rule.get("object_id") == "system_backups" and rule["actions"] == ["execute"]
               for rule in rules)
