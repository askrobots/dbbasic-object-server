"""DELETE /objects/{id}?destroy=true removes the object; it never executes it."""

import json

import object_server
import object_source_changes
import object_versions

from test_object_server import (
    auth_headers,
    enable_admin_token,
    enable_source_writes,
    request,
    write_source,
)

DELETING = "def GET(request):\n    return {'ok': True}\n\ndef DELETE(request):\n    return {'ran_delete': True}\n"
PLAIN = "def GET(request):\n    return {'ok': True}\n"


def destroy(object_id, headers=None, query="destroy=true"):
    return request(
        f"/objects/{object_id}",
        method="DELETE",
        query_string=query,
        headers=headers,
    )


def test_destroy_requires_authentication(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", PLAIN)
    enable_source_writes(monkeypatch, root, tmp_path / "data")

    status, _, payload = destroy("basics_hello")

    assert status == 401
    assert payload["status"] == "error"
    assert source.exists()


def test_destroy_forbidden_when_source_writes_disabled(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", PLAIN)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DBBASIC_ENABLE_SOURCE_WRITES", raising=False)
    enable_admin_token(monkeypatch)

    status, _, payload = destroy("basics_hello", headers=auth_headers())

    assert status == 403
    assert payload["error"].startswith("Source writes are disabled")
    assert source.exists()


def test_destroy_refuses_non_admin_when_enforcement_on(tmp_path, monkeypatch):
    # The admin-token gate runs before the permission engine and the engine
    # always allows the admin role, so a non-admin never reaches it: a wrong
    # token or a gateway-asserted non-admin user is refused at the gate.
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", PLAIN)
    enable_source_writes(monkeypatch, root, tmp_path / "data")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")

    wrong_token = [("authorization", "Token not-the-admin-token")]
    sales = [("x-dbbasic-user-id", "7"), ("x-dbbasic-roles", "sales")]
    for headers in (wrong_token, sales):
        status, _, payload = destroy("basics_hello", headers=headers)
        assert status in (401, 403)
        assert payload["status"] == "error"
        assert source.exists()

    # Admin token with enforcement on is allowed through the engine.
    status, _, _ = destroy("basics_hello", headers=auth_headers())
    assert status == 200
    assert not source.exists()


def test_destroy_unknown_object_is_404(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    root.mkdir()
    enable_source_writes(monkeypatch, root, tmp_path / "data")

    status, _, payload = destroy("basics_missing", headers=auth_headers())

    assert status == 404
    assert payload["status"] == "error"


def test_destroy_removes_object_and_keeps_versions(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", PLAIN)
    data_dir = tmp_path / "data"
    enable_source_writes(monkeypatch, root, data_dir)
    assert request("/objects/basics_hello")[0] == 200

    status, _, payload = destroy("basics_hello", headers=auth_headers())

    assert status == 200
    assert payload["status"] == "ok"
    assert payload["message"] == "Object destroyed: basics_hello"
    assert payload["object_id"] == "basics_hello"
    assert not source.exists()
    assert request("/objects/basics_hello")[0] == 404

    # Source is restorable from history, and the destroy is on the change log.
    manager = object_versions.VersionManager(data_dir)
    assert manager.get_version("basics_hello")["content"] == PLAIN
    changes = object_source_changes.list_source_changes("basics_hello", base_dir=data_dir)
    assert "source_destroy" in json.dumps(changes)


def test_destroy_does_not_execute_objects_own_delete_method(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", DELETING)
    enable_source_writes(monkeypatch, root, tmp_path / "data")

    status, _, payload = destroy("basics_hello", headers=auth_headers())

    assert status == 200
    assert "ran_delete" not in payload
    assert payload["message"] == "Object destroyed: basics_hello"
    assert not source.exists()


def test_plain_delete_still_executes_objects_delete_method(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    source = write_source(root / "basics" / "hello.py", DELETING)
    enable_source_writes(monkeypatch, root, tmp_path / "data")

    for query in ("", "destroy=false", "destroy=1"):
        status, _, payload = destroy("basics_hello", query=query)
        assert status == 200
        assert payload == {"ran_delete": True}
        assert source.exists()
