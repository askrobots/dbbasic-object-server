"""Revoking a grant (DELETE /api/share/{id}) is a delete like any other.

The route keeps its own permission rule (the record's owner, the granter, or
an admin: record_shares has no policy rules by design), and everything after
it is the write path's (docs/dron-write-semantics.md, S30): the collection's
delete hook is asked, the row that was judged is the row that is removed, and
the change is published. It used to call storage directly and skipped all
three.
"""
import json

import object_records
import object_server
from test_object_server import create_identity_session, enable_admin_token, request, session_headers, write_records

SHARES_SCHEMA = {
    "name": "record_shares",
    "version": 1,
    "fields": [
        {"name": "id"},
        {"name": "collection", "type": "text", "required": True},
        {"name": "record_id", "type": "text", "required": True},
        {"name": "user_id", "type": "text", "required": True},
        {"name": "permission", "type": "enum", "enum": ["read", "write"], "default": "read"},
        {"name": "granted_by", "type": "text", "read_only": True},
        {"name": "created_at", "type": "datetime", "read_only": True},
    ],
}
NOTES_SCHEMA = {
    "name": "notes",
    "version": 1,
    "fields": [{"name": "id"}, {"name": "title", "type": "text"}, {"name": "owner_id", "type": "text"}],
}


def share_env(tmp_path, monkeypatch, hook_source=None):
    data_dir = tmp_path / "data"
    objects_root = tmp_path / "objects"
    objects_root.mkdir(parents=True, exist_ok=True)
    write_records(data_dir, "notes", "id\ttitle\towner_id\nn1\tplan\t7\n")
    write_records(data_dir, "record_shares", "id\tcollection\trecord_id\tuser_id\tpermission\tgranted_by\tcreated_at\n")
    schema_dir = data_dir / "schemas"
    schema_dir.mkdir(parents=True, exist_ok=True)
    shares = dict(SHARES_SCHEMA)
    if hook_source is not None:
        shares["hooks"] = {"before_write": "hook_shares"}
        (objects_root / "hook").mkdir(parents=True, exist_ok=True)
        (objects_root / "hook" / "shares.py").write_text(hook_source)
    (schema_dir / "record_shares.json").write_text(json.dumps(shares))
    (schema_dir / "notes.json").write_text(json.dumps(NOTES_SCHEMA))
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_root))
    enable_admin_token(monkeypatch)
    owner, _ = create_identity_session({"user_id": "7"})
    stranger, _ = create_identity_session({"user_id": "9"})
    return data_dir, owner, stranger


def grant(owner, user_id="8"):
    status, _, payload = request(
        "/api/share", method="POST", headers=session_headers(owner),
        body=json.dumps({"collection": "notes", "record_id": "n1", "user_id": user_id}).encode(),
    )
    assert status == 201, payload
    return payload["share"]["id"]


def revoke(token, grant_id):
    return request(f"/api/share/{grant_id}", method="DELETE", headers=session_headers(token))


def grants(data_dir):
    return object_records.read_collection_records("record_shares", base_dir=data_dir)


def test_the_routes_own_answers_are_unchanged(tmp_path, monkeypatch):
    data_dir, owner, stranger = share_env(tmp_path, monkeypatch)
    grant_id = grant(owner)

    status, _, payload = request(f"/api/share/{grant_id}", method="DELETE")
    assert (status, payload) == (401, {"status": "error", "error": "Sharing requires a signed-in session."})
    status, _, payload = revoke(stranger, grant_id)
    assert (status, payload) == (403, {"status": "error", "error": "Not allowed to revoke this grant."})
    assert len(grants(data_dir)) == 1
    status, _, payload = revoke(owner, "no-such-grant")
    assert (status, payload) == (404, {"status": "error", "error": "Grant not found."})

    status, _, payload = revoke(owner, grant_id)
    assert (status, payload) == (200, {"status": "ok"})
    assert grants(data_dir) == []
    status, _, payload = revoke(owner, grant_id)
    assert (status, payload) == (404, {"status": "error", "error": "Grant not found."})


def test_a_revoke_asks_the_collections_delete_hook(tmp_path, monkeypatch):
    data_dir, owner, _ = share_env(
        tmp_path, monkeypatch,
        hook_source=(
            "def BEFORE_WRITE(request):\n"
            "    if request['action'] == 'delete' and request['existing'].get('user_id') == 'kept':\n"
            "        return {'error': 'This grant is kept', 'status': 409}\n"
            "    return None\n"
        ),
    )
    kept = grant(owner, "kept")
    other = grant(owner, "8")

    status, _, payload = revoke(owner, kept)
    assert status == 409
    assert payload["error"] == "This grant is kept" and payload["code"] == "hook_rejected"
    assert [row["id"] for row in grants(data_dir)] == [kept, other]

    assert revoke(owner, other)[0] == 200
    assert [row["id"] for row in grants(data_dir)] == [kept]


def test_a_revoke_removes_only_the_row_it_judged_and_publishes_the_change(tmp_path, monkeypatch):
    data_dir, owner, _ = share_env(tmp_path, monkeypatch)
    grant_id = grant(owner)
    stored = object_records.get_collection_record("record_shares", grant_id, base_dir=data_dir)

    seen = {}
    real_delete = object_records.delete_collection_record

    def spy_delete(collection, record_id, **kwargs):
        seen["judged_rev"] = kwargs.get("judged_rev")
        return real_delete(collection, record_id, **kwargs)

    published = []
    monkeypatch.setattr(object_records, "delete_collection_record", spy_delete)
    monkeypatch.setattr(
        object_server, "_publish_record_change_event",
        lambda change, record=None: published.append((change, record)),
    )

    status, _, payload = revoke(owner, grant_id)
    assert (status, payload) == (200, {"status": "ok"})
    assert seen["judged_rev"] == object_records.compute_record_rev(stored)
    assert len(published) == 1
    change, record = published[0]
    assert change["collection"] == "record_shares" and change["action"] == "delete"
    assert change["record_id"] == grant_id and record["id"] == grant_id


def test_a_grant_that_changed_after_it_was_judged_is_not_removed(tmp_path, monkeypatch):
    """S52: the owner/granter check judged one row; if the row under the
    lock is another, nothing is removed and the caller retries."""
    data_dir, owner, _ = share_env(tmp_path, monkeypatch)
    grant_id = grant(owner)
    real_delete = object_records.delete_collection_record

    def change_then_delete(collection, record_id, **kwargs):
        object_records.update_collection_record(
            collection, record_id, {"permission": "write"}, base_dir=data_dir)
        return real_delete(collection, record_id, **kwargs)

    monkeypatch.setattr(object_records, "delete_collection_record", change_then_delete)
    status, _, payload = revoke(owner, grant_id)
    assert status == 409 and payload["code"] == "conflict"
    assert [row["id"] for row in grants(data_dir)] == [grant_id]


def test_a_cross_origin_cookie_share_or_revoke_is_refused_by_the_global_check(tmp_path, monkeypatch):
    """Neither handler has a cross-origin check of its own (the ones they
    had could never run): app() refuses the request for every route, with
    this status and body, before a handler is reached."""
    data_dir, owner, _ = share_env(tmp_path, monkeypatch)
    grant_id = grant(owner)
    cookie = ("cookie", f"dbbasic_session={owner}")
    body = json.dumps({"collection": "notes", "record_id": "n1", "user_id": "12"}).encode()

    reached = []
    for name in ("_handle_share", "_handle_share_revoke"):
        real = getattr(object_server, name)

        async def spy(*args, _real=real, _name=name, **kwargs):
            reached.append(_name)
            return await _real(*args, **kwargs)

        monkeypatch.setattr(object_server, name, spy)

    for origin in (("origin", "https://evil.example.com"), ("referer", "https://evil.example.com/page")):
        headers = [cookie, ("host", "desk.example.com"), origin]
        for path, method, sent in (("/api/share", "POST", body), (f"/api/share/{grant_id}", "DELETE", b"")):
            status, _, payload = request(path, method=method, body=sent, headers=headers)
            assert status == 403
            assert payload == {"status": "error", "error": "Cross-origin cookie request rejected"}
    assert reached == []
    assert [row["id"] for row in grants(data_dir)] == [grant_id]

    # The same cookie from the box's own origin is the owner at work.
    same = [cookie, ("host", "desk.example.com"), ("origin", "https://desk.example.com")]
    status, _, payload = request("/api/share", method="POST", body=body, headers=same)
    assert status == 201, payload
    status, _, payload = request(f"/api/share/{grant_id}", method="DELETE", headers=same)
    assert (status, payload) == (200, {"status": "ok"})
    assert reached == ["_handle_share", "_handle_share_revoke"]
