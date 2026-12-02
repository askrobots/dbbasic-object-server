"""Scheduled backups to a destination off the box, and the restore test.

The claims these tests hold the module to, because each is a way a backup
can look fine and not be:

- a snapshot taken while writers are writing is still consistent: every
  collection's table agrees with its change log, and the restore test
  passes;
- a snapshot whose bytes rotted at the destination FAILS its restore test,
  and names the file;
- retention deletes only its own old snapshots, never anything else that
  lives at the destination, and never the newest one that passed a test;
- a destination inside the data directory, missing (an unmounted disk) or
  unwritable is refused before anything is written;
- unchanged files are hard links to the previous snapshot, not copies;
- secrets stay out, exactly as object_backup keeps them out.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_backup_schedule as sched
import object_records


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)
    return path


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A small live box (objects, records, schemas, files, users, secrets)
    and an empty destination on its own directory."""
    objects_dir = tmp_path / "live" / "objects"
    data_dir = tmp_path / "live" / "data"
    dest = tmp_path / "offsite"
    dest.mkdir()
    _write(objects_dir / "site" / "home.py", "def GET(request):\n    return {'ok': True}\n")
    _write(data_dir / "schemas" / "notes.json", json.dumps({
        "name": "notes", "fields": [{"name": "id", "type": "string"},
                                    {"name": "title", "type": "string"}]}))
    for index in range(5):
        object_records.create_collection_record(
            "notes", {"id": f"n{index}", "title": f"note {index}"}, base_dir=data_dir)
    _write(data_dir / "collections" / "files" / "records.tsv",
           "id\tname\towner_id\nf1\tphoto.png\tada\n")
    _write(data_dir / "user_files" / "ada" / "f1", b"\x89PNG bytes" * 100)
    _write(data_dir / "permissions" / "policy.json", json.dumps({"rules": []}))
    _write(data_dir / "identity" / "users.tsv",
           "user_id\taccount_id\temail\tdisplay_name\tstatus\troles\tsubscriptions\t"
           "created_at\tupdated_at\nada\tacct1\tada@example.com\tAda\tactive\tadmin\t\t\t\n")
    _write(data_dir / "identity" / "credentials.tsv", "id\tsecret\nx\tHUNTER2\n")
    _write(data_dir / "identity" / "service_keys.tsv", "id\tsecret\nx\tHUNTER2\n")
    _write(data_dir / "exchange" / "private" / "k.key", "HUNTER2")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    env = {sched.DESTINATION_ENV: str(dest), sched.KEEP_ENV: "3"}
    return {"objects": objects_dir, "data": data_dir, "dest": dest, "env": env,
            "tmp": tmp_path}


def _backup(box, **kwargs):
    return sched.run_backup(box["data"], env=box["env"], objects_dir=box["objects"], **kwargs)


def test_a_backup_restores_and_passes_its_restore_test(box):
    result = _backup(box)
    assert result["ok"], result
    assert result["restore_test"]["ok"], result
    snapshot = box["dest"] / result["name"]
    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert manifest["fingerprint"]["collections"]["notes"]["count"] == 5
    assert (snapshot / "data" / "user_files" / "ada" / "f1").is_file()
    assert (snapshot / "objects" / "site" / "home.py").is_file()
    test = json.loads((snapshot / "restore-test.json").read_text())
    assert test["ok"] and test["checked"]["records"] >= 6


def test_secrets_stay_on_the_box(box):
    result = _backup(box)
    snapshot = box["dest"] / result["name"]
    names = {path.relative_to(snapshot).as_posix() for path in snapshot.rglob("*")}
    assert "data/identity/users.tsv" in names
    assert "data/identity/credentials.tsv" not in names
    assert "data/identity/service_keys.tsv" not in names
    assert not any(name.startswith("data/exchange") for name in names)
    for path in snapshot.rglob("*"):
        if path.is_file():
            assert b"HUNTER2" not in path.read_bytes(), path
    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert "identity/credentials.tsv" in manifest["excluded"]
    assert "exchange" in manifest["excluded"]


def test_a_corrupted_backup_fails_the_restore_test_and_names_the_file(box):
    result = _backup(box)
    snapshot = box["dest"] / result["name"]
    target = snapshot / "data" / "collections" / "notes" / "records.tsv"
    data = bytearray(target.read_bytes())
    data[-3] = ord("X") if data[-3] != ord("X") else ord("Y")   # same size, different bytes
    os.chmod(target, 0o600)
    target.write_bytes(bytes(data))
    test = sched.run_restore_test(box["data"], env=box["env"], objects_dir=box["objects"])
    assert test["ok"] is False
    assert any("data/collections/notes/records.tsv" in error for error in test["errors"])
    payload = sched.status(box["data"], env=box["env"], objects_dir=box["objects"])
    assert payload["healthy"] is False
    assert "restore_test_failed" in {problem["id"] for problem in payload["problems"]}


def test_a_missing_file_and_a_stowaway_both_fail_the_restore_test(box):
    result = _backup(box)
    snapshot = box["dest"] / result["name"]
    (snapshot / "data" / "user_files" / "ada" / "f1").unlink()
    _write(snapshot / "data" / "collections" / "notes" / "extra.tsv", "id\nzz\n")
    test = sched.restore_test(snapshot)
    assert not test["ok"]
    joined = " ".join(test["errors"])
    assert "missing from snapshot: data/user_files/ada/f1" in joined
    assert "not in the manifest: data/collections/notes/extra.tsv" in joined


def test_a_manifest_that_disagrees_with_the_loaders_fails(box):
    """The record-level check is independent of the byte-level one: a
    manifest whose recorded count is wrong fails even with every byte intact."""
    result = _backup(box)
    snapshot = box["dest"] / result["name"]
    manifest = json.loads((snapshot / "manifest.json").read_text())
    manifest["fingerprint"]["collections"]["notes"]["count"] = 4
    (snapshot / "manifest.json").write_text(json.dumps(manifest))
    test = sched.restore_test(snapshot)
    assert not test["ok"]
    assert any(error.startswith("collection notes:") for error in test["errors"])


def test_the_restore_test_never_touches_live_data(box):
    before = {path: path.read_bytes() for path in box["data"].rglob("*") if path.is_file()
              and not path.name.startswith(".")}
    result = _backup(box)
    assert result["restore_test"]["ok"]
    after = {path: path.read_bytes() for path in box["data"].rglob("*") if path.is_file()
             and not path.name.startswith(".")}
    assert before == after
    with pytest.raises(sched.BackupScheduleError, match="overlaps live data"):
        sched.restore_test(box["dest"] / result["name"], work_dir=box["data"] / "tmp",
                           live_dirs=(box["data"],))


def test_a_backup_taken_while_writes_happen_is_consistent(box):
    """Writers keep creating notes for the whole backup. Every snapshot's
    notes table must agree with its change log row for row (they are
    captured together under the collection's lock), and the restore test
    must pass."""
    stop = threading.Event()
    written = []

    errors = []

    def writer(prefix):
        index = 0
        try:
            while not stop.is_set():
                object_records.create_collection_record(
                    "notes", {"id": f"{prefix}{index}", "title": "x" * 200},
                    base_dir=box["data"])
                written.append(index)
                index += 1
        except Exception as exc:  # noqa: BLE001 -- surfaced by the assert below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(prefix,)) for prefix in ("wa", "wb")]
    for thread in threads:
        thread.start()
    try:
        while len(written) < 20 and not errors:
            pass
        before = len(written)
        result = _backup(box)
        during = len(written) - before
    finally:
        stop.set()
        for thread in threads:
            thread.join()
    assert not errors
    assert during > 0, "the writers must have been writing during the backup"
    assert result["ok"] and result["restore_test"]["ok"], result
    snapshot = box["dest"] / result["name"]
    rows = object_records.read_collection_records("notes", base_dir=snapshot / "data")
    changes = (snapshot / "data" / "record_changes" / "notes" / "changes.jsonl").read_text()
    created = {json.loads(line)["record_id"] for line in changes.splitlines() if line}
    assert {row["id"] for row in rows} == created
    assert len(rows) > 5


def test_unchanged_files_are_hard_links_to_the_previous_snapshot(box):
    first = _backup(box)
    object_records.create_collection_record("notes", {"id": "n9", "title": "new"},
                                            base_dir=box["data"])
    second = _backup(box, now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert second["ok"] and second["restore_test"]["ok"], second
    assert second["linked"] >= 3 and second["copied"] >= 1
    a = box["dest"] / first["name"] / "data" / "user_files" / "ada" / "f1"
    b = box["dest"] / second["name"] / "data" / "user_files" / "ada" / "f1"
    assert os.stat(a).st_ino == os.stat(b).st_ino
    old = box["dest"] / first["name"] / "data" / "collections" / "notes" / "records.tsv"
    new = box["dest"] / second["name"] / "data" / "collections" / "notes" / "records.tsv"
    assert os.stat(old).st_ino != os.stat(new).st_ino
    assert b"n9" in new.read_bytes() and b"n9" not in old.read_bytes()


def test_a_failed_restore_test_makes_the_next_backup_a_full_copy(box):
    """A rotted file must not be linked forward forever."""
    first = _backup(box)
    (box["dest"] / first["name"] / "restore-test.json").write_text('{"ok": false}')
    second = _backup(box, now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert second["linked"] == 0 and second["linked_from"] is None


def test_retention_deletes_only_its_own_old_snapshots(box):
    other = _write(box["dest"] / "family-photos" / "a.jpg", b"jpg")
    lookalike = box["dest"] / "dbbasic-snapshot-20200101T000000000000Z"
    _write(lookalike / "notes.txt", "a hand-made copy with no manifest of ours")
    start = datetime.now(timezone.utc)
    names = []
    for offset in range(5):
        result = _backup(box, now=start + timedelta(seconds=offset))
        assert result["ok"]
        names.append(result["name"])
    kept = [snap.name for snap in sched.list_snapshots(box["dest"])]
    assert kept == sorted(names, reverse=True)[:3]
    assert other.read_bytes() == b"jpg"
    assert (lookalike / "notes.txt").is_file()


def test_retention_keeps_the_newest_snapshot_that_passed_its_test(box):
    start = datetime.now(timezone.utc)
    names = [sched.create_snapshot(box["dest"], data_dir=box["data"], objects_dir=box["objects"],
                                   now=start + timedelta(seconds=offset))["name"]
             for offset in range(6)]
    for name in names:
        (box["dest"] / name / "restore-test.json").write_text('{"ok": false}')
    (box["dest"] / names[0] / "restore-test.json").write_text('{"ok": true}')
    removed = sched.prune_snapshots(box["dest"], 3)
    assert (box["dest"] / names[0]).is_dir()
    assert sorted(removed) == names[1:3]


def test_partial_snapshots_left_by_a_crash_are_swept(box):
    partial = box["dest"] / ".partial-dbbasic-snapshot-20200101T000000000000Z"
    _write(partial / "data" / "x", "half")
    assert _backup(box)["ok"]
    assert not partial.exists()


def test_a_destination_inside_the_data_directory_is_refused(box):
    inside = box["data"] / "backups-here"
    inside.mkdir()
    env = {sched.DESTINATION_ENV: str(inside)}
    result = sched.run_backup(box["data"], env=env, objects_dir=box["objects"])
    assert result["ok"] is False
    assert "overlaps the data directory" in result["error"]
    assert list(inside.iterdir()) == []
    payload = sched.status(box["data"], env=env, objects_dir=box["objects"])
    assert "destination_refused" in {problem["id"] for problem in payload["problems"]}


def test_a_missing_destination_is_refused_and_never_created(box):
    """An unmounted disk's mount point may be missing or empty; writing a
    "backup" onto the root disk would never leave the box."""
    missing = box["tmp"] / "not-mounted"
    result = sched.run_backup(box["data"], env={sched.DESTINATION_ENV: str(missing)},
                              objects_dir=box["objects"])
    assert result["ok"] is False and "does not exist" in result["error"]
    assert not missing.exists()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can write anywhere")
def test_an_unwritable_destination_is_refused(box):
    os.chmod(box["dest"], 0o500)
    try:
        result = _backup(box)
    finally:
        os.chmod(box["dest"], 0o700)
    assert result["ok"] is False and "not writable" in result["error"]


def test_a_relative_destination_is_refused(box):
    problems = sched.destination_problems("relative/path", data_dir=box["data"])
    assert any("absolute" in problem for problem in problems)


def test_off_by_default_and_quiet(box):
    payload = sched.status(box["data"], env={})
    assert payload["enabled"] is False and payload["problems"] == []
    assert payload["healthy"] is False and "off" in payload["note"]
    assert sched.due(box["data"], env={}) is False
    with pytest.raises(sched.BackupScheduleError):
        sched.run_backup(box["data"], env={})


def test_status_is_healthy_only_after_a_backup_and_a_passing_test(box):
    payload = sched.status(box["data"], env=box["env"], objects_dir=box["objects"])
    assert payload["healthy"] is False
    assert {"backup_missing", "restore_test_missing"} <= {p["id"] for p in payload["problems"]}
    _backup(box)
    payload = sched.status(box["data"], env=box["env"], objects_dir=box["objects"])
    assert payload["healthy"] is True, payload["problems"]
    assert payload["last_good_backup"]["files"] >= 5


def test_a_stale_backup_is_a_problem(box):
    _backup(box)
    later = datetime.now(timezone.utc) + timedelta(days=3)
    payload = sched.status(box["data"], env=box["env"], objects_dir=box["objects"], now=later)
    ids = {problem["id"] for problem in payload["problems"]}
    assert {"backup_stale", "restore_test_stale"} <= ids
    assert payload["healthy"] is False


def test_due_follows_the_interval_and_retries_a_failure_sooner(box):
    env = dict(box["env"], **{sched.INTERVAL_ENV: "86400"})
    assert sched.due(box["data"], env=env)
    sched.run_backup(box["data"], env=env, objects_dir=box["objects"])
    now = datetime.now(timezone.utc)
    assert not sched.due(box["data"], env=env, now=now + timedelta(hours=2))
    assert sched.due(box["data"], env=env, now=now + timedelta(days=1, minutes=1))
    bad = dict(env, **{sched.DESTINATION_ENV: str(box["tmp"] / "gone")})
    sched.run_backup(box["data"], env=bad, objects_dir=box["objects"])
    assert sched.due(box["data"], env=bad, now=datetime.now(timezone.utc) + timedelta(hours=2))


def test_a_failed_backup_never_looks_healthy_even_after_an_older_good_one(box):
    _backup(box)
    bad = dict(box["env"], **{sched.DESTINATION_ENV: str(box["tmp"] / "gone")})
    sched.run_backup(box["data"], env=bad, objects_dir=box["objects"])
    payload = sched.status(box["data"], env=box["env"], objects_dir=box["objects"])
    assert "backup_failed" in {problem["id"] for problem in payload["problems"]}
    assert payload["healthy"] is False


def test_restore_copies_a_snapshot_back_and_refuses_to_clobber(box):
    result = _backup(box)
    snapshot = box["dest"] / result["name"]
    target = box["tmp"] / "restored"
    summary = sched.restore_snapshot(snapshot, objects_dir=target / "objects",
                                     data_dir=target / "data")
    assert summary["files"] >= 5
    rows = object_records.read_collection_records("notes", base_dir=target / "data")
    assert sorted(row["id"] for row in rows) == [f"n{i}" for i in range(5)]
    with pytest.raises(sched.BackupScheduleError, match="already exists"):
        sched.restore_snapshot(snapshot, objects_dir=target / "objects", data_dir=target / "data")


def test_the_after_command_hook_runs_with_the_snapshot_path(box, tmp_path):
    marker = tmp_path / "hook-ran.txt"
    script = _write(tmp_path / "hook.py",
                    "import sys, pathlib\n"
                    f"pathlib.Path({str(marker)!r}).write_text(sys.argv[1])\n")
    import sys
    env = dict(box["env"], **{sched.AFTER_COMMAND_ENV: f"{sys.executable} {script}"})
    result = sched.run_backup(box["data"], env=env, objects_dir=box["objects"])
    assert result["after_command"]["ok"], result["after_command"]
    assert marker.read_text().endswith(result["name"])


def test_a_failing_after_command_is_a_problem(box):
    env = dict(box["env"], **{sched.AFTER_COMMAND_ENV: "/nonexistent/encrypt-and-ship"})
    result = sched.run_backup(box["data"], env=env, objects_dir=box["objects"])
    assert result["after_command"]["ok"] is False
    payload = sched.status(box["data"], env=env, objects_dir=box["objects"])
    assert "after_command_failed" in {problem["id"] for problem in payload["problems"]}


def test_a_second_run_against_the_same_destination_is_refused_while_one_runs(box):
    with sched._destination_lock(box["dest"]):
        with pytest.raises(sched.BackupScheduleError, match="already running"):
            _backup(box)


def test_the_cli_runs_tests_and_reports(box, monkeypatch, capsys):
    monkeypatch.setenv(sched.DESTINATION_ENV, str(box["dest"]))
    assert sched.main(["run", "--data-dir", str(box["data"]),
                       "--objects-dir", str(box["objects"])]) == 0
    capsys.readouterr()
    assert sched.main(["test", "--data-dir", str(box["data"]),
                       "--objects-dir", str(box["objects"])]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    assert sched.main(["status", "--data-dir", str(box["data"]),
                       "--objects-dir", str(box["objects"])]) == 0
    assert json.loads(capsys.readouterr().out)["healthy"] is True


def test_a_run_whose_process_died_does_not_show_as_running(box):
    import subprocess
    import sys

    child = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                           capture_output=True, text=True, check=True)
    dead_pid = int(child.stdout)
    sched._record(box["data"], running={"kind": "backup", "started_at": "2026-01-01T00:00:00Z",
                                        "pid": dead_pid})
    assert sched.status(box["data"], env=box["env"])["running"] is None
    sched._record(box["data"], running={"kind": "backup", "started_at": "2026-01-01T00:00:00Z",
                                        "pid": os.getpid()})
    assert sched.status(box["data"], env=box["env"])["running"]["kind"] == "backup"


def test_status_history_is_bounded(box):
    for _ in range(sched.HISTORY_LIMIT + 5):
        sched._record(box["data"], event={"kind": "backup", "ok": True})
    assert len(sched.read_status(box["data"])["history"]) == sched.HISTORY_LIMIT
