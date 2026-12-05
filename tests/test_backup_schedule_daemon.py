"""The daemon runs scheduled backups: off by default, on a thread, loudly.

A backup nobody starts is the failure this exists to end, and a backup
that stops the scheduler while it copies a large box would trade one
silent failure for another -- so the pass starts a thread and returns.
"""
from __future__ import annotations

import json

import pytest

import object_backup_schedule as sched
import object_daemon
import object_records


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
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    return {"objects": objects_dir, "data": data_dir, "dest": dest}


def test_the_pass_does_nothing_when_no_destination_is_set(box, monkeypatch):
    monkeypatch.delenv(sched.DESTINATION_ENV, raising=False)
    assert object_daemon.process_scheduled_backup(base_dir=box["data"]) is None
    assert not sched.status_path(box["data"]).exists()


def test_the_pass_runs_a_backup_on_a_thread_and_logs_the_outcome(box, monkeypatch, capsys):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    thread = object_daemon.process_scheduled_backup(base_dir=box["data"],
                                                    objects_dir=box["objects"])
    assert thread is not None
    thread.join(timeout=120)
    out = capsys.readouterr().out
    assert "[INFO] Backup: dbbasic-snapshot-" in out and "restore test ok" in out
    assert len(sched.list_snapshots(box["dest"])) == 1
    # Not due again until the interval has passed.
    assert object_daemon.process_scheduled_backup(base_dir=box["data"]) is None


def test_a_failed_backup_is_an_error_line(box, monkeypatch, capsys):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["data"] / "inside"))
    (box["data"] / "inside").mkdir()
    thread = object_daemon.process_scheduled_backup(base_dir=box["data"],
                                                    objects_dir=box["objects"])
    thread.join(timeout=60)
    out = capsys.readouterr().out
    assert "[ERROR] Backup: FAILED:" in out and "overlaps the data directory" in out


def test_a_failed_restore_test_is_an_error_line_not_an_info_line(capsys):
    object_daemon._log_backup_outcome("backup", {
        "ok": True, "name": "dbbasic-snapshot-x", "files": 3, "bytes": 10, "linked": 0,
        "copied": 3, "copied_bytes": 10, "total_seconds": 1,
        "restore_test": {"ok": False, "errors": ["content does not match the manifest: x"]}})
    out = capsys.readouterr().out
    assert "[ERROR]" in out and "restore test FAILED" in out
    assert "[INFO]" not in out


def test_the_daemon_loop_calls_the_backup_pass():
    """Wired into main(), not just defined: a pass the loop never calls
    is the silent failure this whole file is about."""
    import inspect

    # The loop body lives in _primary_passes (main calls run_passes), so a
    # follower can skip it; tests/test_replication_daemon.py pins the order.
    assert "process_scheduled_backup(base_dir=base_dir)" in inspect.getsource(
        object_daemon._primary_passes)
    assert "run_passes(" in inspect.getsource(object_daemon.main)
    assert "Backups:" in inspect.getsource(object_daemon.main)


def test_status_file_records_a_run_in_progress_and_clears_it(box, monkeypatch):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    seen = []
    real = sched.create_snapshot

    def spying(*args, **kwargs):
        seen.append(json.loads(sched.status_path(box["data"]).read_text()).get("running"))
        return real(*args, **kwargs)

    monkeypatch.setattr(sched, "create_snapshot", spying)
    sched.run_backup(box["data"], objects_dir=box["objects"])
    assert seen and seen[0]["kind"] == "backup"
    assert sched.read_status(box["data"]).get("running") is None
