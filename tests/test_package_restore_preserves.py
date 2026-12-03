"""A package restore rolls the runtime back; it does not roll back the audit
trail, the identity registry or any history (versions, change logs, logs):
the restore is added to the histories as a new entry instead.

The permission audit log (data/permissions/audit.jsonl and its rotated
segments) records who was allowed or refused what. A package restore is a
whole-runtime rollback with prune, and data/permissions is a runtime root,
so it used to overwrite the log with the snapshot's copy and delete every
segment written since: the record of what happened between the install and
the rollback was gone, erased by the very action it should have recorded.
"""

import json

import pytest

from test_object_server import (
    auth_headers,
    enable_admin_token,
    request,
    write_package,
    write_source,
)


@pytest.fixture
def env(tmp_path, monkeypatch):
    packages_root = tmp_path / "packages"
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    write_source(object_root / "site" / "home.py", "def GET(request): return {'before': True}\n")
    write_package(
        packages_root,
        "hello-world",
        {
            "id": "hello-world",
            "name": "Hello World",
            "version": "0.1.0",
            "objects": [{"id": "hello_world", "path": "objects/hello/world.py"}],
        },
        files=(("objects/hello/world.py", "def GET(request): return {'new': True}\n"),),
    )
    write_package(
        packages_root,
        "contacts-app",
        {
            "id": "contacts-app",
            "name": "Contacts",
            "version": "0.1.0",
            "objects": [{"id": "contacts_page", "path": "objects/contacts/page.py"}],
            "schemas": [{"collection": "contacts", "path": "schemas/contacts.json"}],
            "seed": [{"collection": "contacts", "path": "seed/contacts.tsv"}],
        },
        files=(
            ("objects/contacts/page.py", "def GET(request): return {'page': 1}\n"),
            ("schemas/contacts.json",
             '{"name":"contacts","fields":[{"name":"id","type":"text"},{"name":"name","type":"text"}]}\n'),
            ("seed/contacts.tsv", "id\tname\nc1\tAlice\n"),
        ),
    )
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(packages_root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(object_root))
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_INSTALLS", "true")
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_RESTORE", "true")
    monkeypatch.setenv("DBBASIC_ENABLE_SOURCE_WRITES", "true")
    monkeypatch.delenv("DBBASIC_BACKUPS_DIR", raising=False)
    enable_admin_token(monkeypatch)
    return data_dir, object_root


def test_package_restore_keeps_the_permission_audit_log(env):
    data_dir, object_root = env
    permissions = data_dir / "permissions"
    permissions.mkdir(parents=True, exist_ok=True)
    (permissions / "audit.jsonl").write_text('{"before": "install"}\n')

    status, _, result = request(
        "/packages/hello-world/install", method="POST",
        body=json.dumps({"allow_replace": True}).encode(), headers=auth_headers(),
    )
    assert status == 201, result
    change = result["changes"]["installed"]

    # What happened after the install: written to the live log and rotated.
    (permissions / "audit.jsonl").write_text(
        '{"before": "install"}\n{"after": "install"}\n')
    rotated = permissions / "audit-0000000001-20990101T000000000000Z.jsonl"
    rotated.write_text('{"rotated": "after install"}\n')

    status, _, restored = request(
        "/packages/hello-world/restore", method="POST",
        body=json.dumps({"change_id": change["change_id"], "confirm": "restore-runtime"}).encode(),
        headers=auth_headers(),
    )
    assert status == 200, restored
    # The runtime rolled back ...
    assert not (object_root / "hello" / "world.py").exists()
    # ... and the audit trail did not.
    assert '{"after": "install"}' in (permissions / "audit.jsonl").read_text()
    assert rotated.read_text() == '{"rotated": "after install"}\n'


def test_package_restore_does_not_reactivate_a_user_disabled_since_the_install(env):
    """users.tsv rode back with the snapshot: a user disabled after the install
    was active again, and their password (never in the archive) still worked."""
    status, _, payload = request(
        "/identity/users", method="POST",
        body=json.dumps({"user_id": "42", "display_name": "Pat", "roles": ["editor"]}).encode(),
        headers=auth_headers(),
    )
    assert status in (200, 201), payload
    status, _, result = request(
        "/packages/hello-world/install", method="POST",
        body=json.dumps({"allow_replace": True}).encode(), headers=auth_headers(),
    )
    assert status == 201, result
    change = result["changes"]["installed"]
    status, _, payload = request(
        "/identity/users/42/status", method="PUT",
        body=json.dumps({"status": "disabled"}).encode(), headers=auth_headers(),
    )
    assert status == 200, payload

    status, _, restored = request(
        "/packages/hello-world/restore", method="POST",
        body=json.dumps({"change_id": change["change_id"], "confirm": "restore-runtime"}).encode(),
        headers=auth_headers(),
    )
    assert status == 200, restored
    status, _, payload = request("/identity/users/42", headers=auth_headers())
    assert status == 200, payload
    user = payload.get("user", payload)
    assert user["status"] == "disabled"


def _install(package_id):
    status, _, result = request(
        f"/packages/{package_id}/install", method="POST",
        body=json.dumps({"allow_replace": True}).encode(), headers=auth_headers(),
    )
    assert status == 201, result
    return result["changes"]["installed"]


def _restore(package_id, change):
    status, _, restored = request(
        f"/packages/{package_id}/restore", method="POST",
        body=json.dumps({"change_id": change["change_id"], "confirm": "restore-runtime"}).encode(),
        headers=auth_headers(),
    )
    assert status == 200, restored
    return restored


def _put_source(object_id, code):
    status, _, payload = request(
        f"/objects/{object_id}", method="PUT", query_string="source=true",
        body=json.dumps({"code": code, "message": "edited after install"}).encode(),
        headers=auth_headers(),
    )
    assert status == 200, payload


def test_package_restore_keeps_the_package_change_log(env):
    """The install's own `installed` entry was written after the snapshot, so
    the rollback used to erase it: the log said the restore undid an install
    that, by the log, never finished."""
    change = _install("hello-world")
    _restore("hello-world", change)

    status, _, history = request("/packages/hello-world/changes", headers=auth_headers())
    assert status == 200, history
    actions = [entry["action"] for entry in history["changes"]]
    assert actions[:2] == ["rolled_back", "restore_requested"]
    assert "installed" in actions
    assert change["change_id"] in [entry["change_id"] for entry in history["changes"]]


def test_package_restore_keeps_source_history_and_records_itself(env):
    import object_source_changes
    import object_versions

    data_dir, object_root = env
    change = _install("hello-world")
    # Edited after the install: one object the snapshot has (rolled back to
    # its old content), one it does not (removed by the rollback).
    _put_source("site_home", "def GET(request): return {'edited': True}\n")
    _put_source("hello_world", "def GET(request): return {'edited': 'hello'}\n")

    restored = _restore("hello-world", change)

    versions = object_versions.VersionManager(data_dir)
    # site_home: the edit is still in its history, and the rollback is a new
    # version holding the snapshot's content -- not a rewind.
    home = versions.get_history("site_home")
    assert [v["message"] for v in home][1] == "edited after install"
    assert home[0]["message"].startswith("Package restore: hello-world")
    assert versions.get_version("site_home")["content"] == "def GET(request): return {'before': True}\n"
    assert (object_root / "site" / "home.py").read_text() == "def GET(request): return {'before': True}\n"
    home_changes = object_source_changes.list_source_changes("site_home", base_dir=data_dir)["changes"]
    assert home_changes[0]["action"] == "source_rollback"
    assert home_changes[0]["details"]["package_restore"]["from_change_id"] == change["change_id"]
    assert home_changes[0]["actor"]
    assert any(entry["action"] == "source_update" for entry in home_changes[1:])

    # hello_world: removed by the rollback, its edits and last content kept.
    assert not (object_root / "hello" / "world.py").exists()
    assert versions.get_version("hello_world")["content"] == "def GET(request): return {'edited': 'hello'}\n"
    world_changes = object_source_changes.list_source_changes("hello_world", base_dir=data_dir)["changes"]
    assert world_changes[0]["action"] == "source_destroy"
    assert restored["history"]["source_changes"] >= 2
    assert restored["history"]["failed"] == 0


def test_package_restore_keeps_record_history_and_records_the_rows_it_removed(env):
    import object_record_changes

    data_dir, _ = env
    change = _install("contacts-app")
    status, _, payload = request(
        "/collections/contacts/records", method="POST",
        body=json.dumps({"id": "c2", "name": "Bob"}).encode(), headers=auth_headers(),
    )
    assert status in (200, 201), payload
    assert object_record_changes.list_record_changes("contacts", base_dir=data_dir)["total"] >= 1

    restored = _restore("contacts-app", change)

    assert not (data_dir / "collections" / "contacts" / "records.tsv").exists()
    changes = object_record_changes.list_record_changes("contacts", base_dir=data_dir)["changes"]
    # Bob's create is still there, and the rollback's deletes are new entries.
    assert any(c["record_id"] == "c2" and c["action"] == "create" for c in changes)
    deletes = {c["record_id"]: c for c in changes if c["action"] == "delete"}
    assert set(deletes) == {"c1", "c2"}
    assert deletes["c2"]["before"]["name"] == "Bob"
    assert deletes["c2"]["message"].startswith("Package restore: contacts-app")
    assert restored["history"]["record_changes"] == 2


def test_package_restore_keeps_object_logs(env):
    data_dir, _ = env
    change = _install("hello-world")
    log_dir = data_dir / "logs" / "hello_world"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "log.tsv").write_text("timestamp\tlevel\tmessage\n2099-01-01\tINFO\tran after install\n")

    _restore("hello-world", change)

    assert "ran after install" in (log_dir / "log.tsv").read_text()
