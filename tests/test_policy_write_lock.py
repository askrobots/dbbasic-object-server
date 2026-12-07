"""One policy writer at a time, in this process and across processes.

Review of DRON A5 (closing check): PUT /permissions/policy runs
replace_policy in a worker thread since the combining switch report, and
save_policy wrote a fixed temp name (.policy.json.tmp) with no lock. Six
threads saving at once produced 115 FileNotFoundErrors (500s) and a
policy.json holding two payloads ("Extra data"), so every non-admin request
got 503. Another process (an install, the daemon, a restore) could do the
same before A5. object_permission_store.policy_write_lock now serialises
every writer's read-check-write, and save_policy writes a unique, fsynced
temp file.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import object_backup
import object_packages
import object_permission_store as store
import object_permissions

ROOT = Path(__file__).resolve().parent.parent


def _policy(marker: str, size: int) -> dict:
    return {"access_mode": "role_based", "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": f"c{i}",
         "row_filter": {"owner_id": "$user_id"}, "reason": f"{marker} " + "x" * 200}
        for i in range(size)]}


def _canonical(payload: dict) -> dict:
    return object_permissions.policy_to_dict(object_permissions.policy_from_dict(payload))


def _final_is_one_of(base_dir, payloads) -> None:
    text = store.policy_path(base_dir).read_text()
    stored = json.loads(text)  # raises on a torn or doubled file
    assert _canonical(stored) in [_canonical(p) for p in payloads]
    leftovers = [p.name for p in store.policy_path(base_dir).parent.iterdir()
                 if p.name.startswith(".policy.json.") and p.suffix == ".tmp"]
    assert leftovers == []


def test_threads_saving_at_once_each_succeed_and_leave_one_whole_policy(tmp_path):
    """The reviewer's race.py: six threads, distinct valid policies."""
    payloads = [_policy(f"t{i}", 300 if i % 2 else 3) for i in range(6)]
    errors: list[BaseException] = []

    def save_many(payload):
        for _ in range(25):
            try:
                store.replace_policy(json.loads(json.dumps(payload)), tmp_path)
            except BaseException as exc:  # noqa: BLE001 - every failure is the finding
                errors.append(exc)

    threads = [threading.Thread(target=save_many, args=(p,)) for p in payloads]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    _final_is_one_of(tmp_path, payloads)
    store._POLICY_CACHE.clear()
    assert store.load_policy(tmp_path).rules is not None


_SAVER = textwrap.dedent("""
    import json, sys
    sys.path.insert(0, sys.argv[1])
    import object_permission_store as store
    base, marker = sys.argv[2], sys.argv[3]
    payload = {"access_mode": "role_based", "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": f"c{i}",
         "row_filter": {"owner_id": "$user_id"}, "reason": marker + " " + "x" * 200}
        for i in range(200)]}
    for _ in range(30):
        store.save_policy(store.object_permissions.policy_from_dict(payload), base)
""")


def test_processes_saving_at_once_leave_one_whole_policy(tmp_path):
    """Across processes the in-process lock does nothing: the flock on
    .policy.json.lock and the unique temp name are what hold."""
    script = tmp_path / "saver.py"
    script.write_text(_SAVER)
    base = tmp_path / "data"
    markers = [f"p{i}" for i in range(4)]
    procs = [subprocess.Popen([sys.executable, str(script), str(ROOT), str(base), marker],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
             for marker in markers]
    outcomes = [proc.communicate(timeout=120) for proc in procs]
    assert [proc.returncode for proc in procs] == [0] * len(procs), [err[-400:] for _, err in outcomes]
    payloads = [{"access_mode": "role_based", "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": f"c{i}",
         "row_filter": {"owner_id": "$user_id"}, "reason": marker + " " + "x" * 200}
        for i in range(200)]} for marker in markers]
    _final_is_one_of(base, payloads)


@pytest.mark.skipif(getattr(store, "fcntl", 0) is None, reason="no fcntl: no cross-process lock on this platform")
def test_a_save_waits_while_another_process_holds_the_lock(tmp_path):
    holder = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(f"""
            import sys, time
            sys.path.insert(0, {str(ROOT)!r})
            import object_permission_store as store
            with store.policy_write_lock({str(tmp_path)!r}):
                print("held", flush=True)
                time.sleep(1.5)
        """)], stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        store.replace_policy({"access_mode": "role_based", "rules": []}, tmp_path)
        waited = time.monotonic() - started
    finally:
        holder.wait(timeout=30)
    assert waited >= 0.8, waited


def test_the_lock_is_reentrant_in_one_thread(tmp_path):
    with store.policy_write_lock(tmp_path):
        assert store.holds_policy_write_lock(tmp_path)
        store.replace_policy({"access_mode": "role_based", "rules": []}, tmp_path)
        assert store.holds_policy_write_lock(tmp_path)
    assert not store.holds_policy_write_lock(tmp_path)


def test_the_installers_load_modify_save_holds_the_lock(tmp_path, monkeypatch):
    """A package install loads the policy, merges its rules and saves: an
    operator's save landing between the load and the save was lost."""
    seen: list[bool] = []
    real = store.load_policy

    def watching(base_dir=store.DEFAULT_DATA_DIR):
        seen.append(store.holds_policy_write_lock(base_dir))
        return real(base_dir)

    monkeypatch.setattr(store, "load_policy", watching)
    import dataclasses

    rule = dataclasses.replace(object_permissions.PermissionRule.allow(
        "registered", ["read"], collection="notes", reason="r"), package="app-x")
    object_packages._merge_permission_rules([rule], base_dir=tmp_path)
    object_packages._apply_permission_retractions(
        "app-x", shipped=[], retracted=[rule], baseline=None, base_dir=tmp_path)
    assert seen and all(seen), seen


# --- restore ---------------------------------------------------------------------------

def test_a_restore_holds_the_lock_while_it_checks_and_writes_and_keeps_the_lock_file(tmp_path):
    objects_dir, data_dir = tmp_path / "objects", tmp_path / "data"
    (objects_dir / "site").mkdir(parents=True)
    (objects_dir / "site" / "home.py").write_text("def GET(request): return {}\n")
    store.replace_policy({"access_mode": "role_based", "rules": []}, data_dir)
    backup = tmp_path / "runtime.tar.gz"
    object_backup.create_runtime_backup(backup, objects_dir=objects_dir, data_dir=data_dir)
    lock_file = store.policy_path(data_dir).with_name(store.POLICY_LOCK_FILE)
    assert lock_file.exists()
    held = []
    object_backup.restore_runtime_backup(
        backup, objects_dir=objects_dir, data_dir=data_dir, overwrite=True, prune_extra=True,
        policy_check=lambda: held.append(store.holds_policy_write_lock(data_dir)))
    assert held == [True]
    assert lock_file.exists(), "pruning deleted the writers' lock file"


def test_the_package_restore_route_refuses_when_a_save_lands_before_it_writes(tmp_path, monkeypatch):
    """The difference was previewed and confirmed; a PUT saved meanwhile,
    between the route's check and its writes. Under the lock the route
    checks again and refuses rather than overwriting that save."""
    import test_package_restore_policy_diff as restore_tests

    data_dir, object_root = restore_tests.env.__wrapped__(tmp_path, monkeypatch)
    change = restore_tests._installed_then_tightened(data_dir)
    _, _, preview = restore_tests._restore({"change_id": change["change_id"], "preview": True})
    landed = restore_tests._policy(restore_tests.ALLOW_NOTES, restore_tests.DENY_NOTES_DELETE,
                                   {**restore_tests.DENY_NOTES_DELETE, "actions": ["update"]})
    real = object_backup.restore_runtime_backup

    def racing_writer_first(*args, **kwargs):
        store.replace_policy(json.loads(json.dumps(landed)), data_dir)
        return real(*args, **kwargs)

    monkeypatch.setattr(object_backup, "restore_runtime_backup", racing_writer_first)
    status, _, refused = restore_tests._restore({
        "change_id": change["change_id"], "confirm": "restore-runtime",
        "policy_diff_hash": preview["policy_diff_hash"]})
    assert status == 409, refused
    assert "changed while it was being restored" in refused["error"]
    assert _canonical(json.loads(store.policy_path(data_dir).read_text())) == _canonical(landed)
    assert (object_root / "hello" / "world.py").exists()


def test_the_cli_restore_refuses_when_a_save_lands_after_the_confirmation(tmp_path, capsys, monkeypatch):
    import test_package_restore_policy_diff as restore_tests

    live = restore_tests._policy(restore_tests.ALLOW_NOTES, restore_tests.DENY_NOTES_DELETE)
    backup, objects_dir, data_dir = restore_tests._cli_backup_with_policy(
        tmp_path, restore_tests._policy(restore_tests.ALLOW_NOTES), live)
    landed = restore_tests._policy(restore_tests.ALLOW_NOTES, restore_tests.DENY_NOTES_DELETE,
                                   {**restore_tests.DENY_NOTES_DELETE, "actions": ["update"]})
    real = object_backup.restore_runtime_backup

    def racing_writer_first(*args, **kwargs):
        store.replace_policy(json.loads(json.dumps(landed)), data_dir)
        return real(*args, **kwargs)

    monkeypatch.setattr(object_backup, "restore_runtime_backup", racing_writer_first)
    code = restore_tests._cli(backup, "--objects-dir", objects_dir, "--data-dir", data_dir,
                              "--overwrite", "--prune-extra", "--yes")
    capsys.readouterr()
    assert code == 1
    assert _canonical(json.loads(store.policy_path(data_dir).read_text())) == _canonical(landed)

