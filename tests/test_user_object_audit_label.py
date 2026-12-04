"""The permission audit log does not file a user object under a collection.

`u_1_appointments` was audited with `"collection": "appointments"`, read out
of the owner's chosen name, while the docs (and the gate, for allow rules)
say a user object is in no collection's scope. An operator filtering the
audit by `collection=appointments` saw a private object among a collection's
traffic. The entry now says `"collection": null` for a user object; system
objects keep the collection their id starts with. The decision itself is
unchanged: deny rules naming the collection still apply to the object.
"""

import asyncio

import object_permission_audit
import object_permission_store
import object_server


def call(path, headers):
    async def run():
        scope = {"type": "http", "method": "GET", "path": path, "query_string": b"",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            pass

        await object_server.app(scope, receive, send)

    asyncio.run(run())


def test_audit_entry_for_a_user_object_names_no_collection(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    (objects_dir / "users" / "1").mkdir(parents=True)
    (objects_dir / "tools").mkdir(parents=True)
    (objects_dir / "users" / "1" / "appointments.py").write_text(
        "def GET(request):\n    return {}\n")
    (objects_dir / "tools" / "cli.py").write_text("def GET(request):\n    return {}\n")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_USER_CODE_ISOLATION", "unsafe-dev")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    object_permission_store.replace_policy({"access_mode": "role_based", "rules": []}, data_dir)

    call("/objects/u_1_appointments", {"X-DBBasic-User-Id": "1"})
    call("/objects/tools_cli", {"X-DBBasic-User-Id": "1"})

    entries = {e["object_id"]: e for e in object_permission_audit.get_permission_audit(data_dir)}
    assert entries["u_1_appointments"]["collection"] is None
    assert entries["tools_cli"]["collection"] == "tools"
    assert object_permission_audit.get_permission_audit(data_dir, collection="appointments") == []
