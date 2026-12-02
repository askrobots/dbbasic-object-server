"""Scheduled backups on the admin surface: status, alerts, and the triggers.

A backup or restore test that fails must never look healthy, so the
failure has to reach the places an admin actually looks -- /admin/status
`alerts` first of all -- and it must reach nobody else.
"""
from __future__ import annotations

import json

import pytest
from test_object_server import auth_headers, enable_admin_token, request

import object_backup_schedule as sched
import object_records
import object_server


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
        {"name": "notes", "fields": [{"name": "id", "type": "string"},
                                     {"name": "title", "type": "string"}]}))
    object_records.create_collection_record("notes", {"id": "n1", "title": "a"},
                                            base_dir=data_dir)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    enable_admin_token(monkeypatch)
    return {"objects": objects_dir, "data": data_dir, "dest": dest}


def _join():
    thread = sched._BACKGROUND.get("run")
    if thread is not None:
        thread.join(timeout=120)


def test_backups_off_raise_no_alert_and_say_so(box, monkeypatch):
    monkeypatch.delenv(sched.DESTINATION_ENV, raising=False)
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert status == 200
    assert payload["alerts"] == []
    assert payload["scheduled_backups"]["enabled"] is False
    assert payload["capabilities"]["backups"]["destination_configured"] is False
    status, _, payload = request("/admin/backups/scheduled/run", method="POST",
                                 headers=auth_headers())
    assert status == 409 and sched.DESTINATION_ENV in payload["error"]


def test_back_up_now_then_status_is_healthy(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert any("BACKUPS NEED ATTENTION" in alert for alert in payload["alerts"])

    status, _, payload = request("/admin/backups/scheduled/run", method="POST",
                                 headers=auth_headers())
    assert status == 202 and payload["started"] == "backup"
    _join()
    status, _, payload = request("/admin/backups/scheduled", headers=auth_headers())
    assert status == 200
    backups = payload["scheduled_backups"]
    assert backups["healthy"] is True, backups["problems"]
    assert backups["last_good_backup"]["name"].startswith("dbbasic-snapshot-")
    assert backups["last_restore_test"]["ok"] is True
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert payload["alerts"] == []

    status, _, payload = request("/admin/backups/scheduled/test", method="POST",
                                 headers=auth_headers())
    assert status == 202 and payload["started"] == "restore_test"
    _join()


def test_a_failed_restore_test_is_an_admin_alert(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    sched.run_backup(box["data"], objects_dir=box["objects"])
    snapshot = sched.list_snapshots(box["dest"])[0]
    target = snapshot / "objects" / "site" / "home.py"
    target.write_text("def GET(request):\n    return {'tampered': True}\n")
    request("/admin/backups/scheduled/test", method="POST", headers=auth_headers())
    _join()
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert payload["scheduled_backups"]["healthy"] is False
    assert any("restore test" in alert for alert in payload["alerts"])


def test_testing_with_nothing_to_test_is_refused(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    status, _, payload = request("/admin/backups/scheduled/test", method="POST",
                                 headers=auth_headers())
    assert status == 409 and "no snapshot" in payload["error"]


def test_the_scheduled_routes_are_admin_only(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    for path, method in (("/admin/backups/scheduled", "GET"),
                         ("/admin/backups/scheduled/run", "POST"),
                         ("/admin/backups/scheduled/test", "POST")):
        status, _, _ = request(path, method=method)
        assert status == 401, path
    assert not sched.list_snapshots(box["dest"])


def test_a_second_trigger_while_one_runs_is_refused(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    import threading

    release = threading.Event()
    blocker = threading.Thread(target=release.wait)
    blocker.start()
    sched._BACKGROUND["run"] = blocker
    try:
        status, _, payload = request("/admin/backups/scheduled/run", method="POST",
                                     headers=auth_headers())
        assert status == 409 and "already running" in payload["error"]
    finally:
        release.set()
        blocker.join()
