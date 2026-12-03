"""A package restore rolls the runtime back; it does not roll back the audit
trail or the identity registry.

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
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(packages_root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(object_root))
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_INSTALLS", "true")
    monkeypatch.setenv("DBBASIC_ENABLE_PACKAGE_RESTORE", "true")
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
