"""Tests for user file storage: bytes module and the /api/files surface."""

import json

import pytest

import object_records
import object_server
import object_user_files

from test_object_server import (
    create_identity_session,
    enable_admin_token,
    raw_request,
    request,
    save_permission_policy,
    write_records,
)

FILES_POLICY = {
    "access_mode": "role_based",
    "rules": [
        {
            "effect": "allow",
            "principal": "registered",
            "actions": ["create", "read", "update", "delete"],
            "collection": "files",
            "row_filter": {"owner_id": "$user_id"},
            "reason": "own files",
        },
        {
            "effect": "allow",
            "principal": "public",
            "actions": ["read"],
            "collection": "files",
            "row_filter": {"is_public": "true"},
            "reason": "public files",
        },
    ],
}


def multipart_body(field, filename, content, extra=()):
    boundary = "testboundary42"
    parts = []
    for name, value in extra:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; '
            f'filename="{filename}"\r\nContent-Type: text/plain\r\n\r\n'
        ).encode()
        + content
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def files_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(
        data_dir,
        "files",
        "id\tfilename\tcontent_type\tsize\tdescription\tproject_id\tis_public\towner_id\n",
    )
    schema_file = data_dir / "schemas" / "files.json"
    schema_file.parent.mkdir(parents=True, exist_ok=True)
    schema_file.write_text(
        json.dumps(
            {
                "fields": [
                    {"name": "id"},
                    {"name": "filename", "required": True},
                    {"name": "content_type"},
                    {"name": "size", "type": "integer"},
                    {"name": "description"},
                    {"name": "is_public", "type": "boolean", "default": "false"},
                    {"name": "owner_id"},
                ]
            }
        )
    )
    save_permission_policy(data_dir, FILES_POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(object_server.USER_FILES_ENABLED_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    enable_admin_token(monkeypatch)
    return data_dir


def test_module_save_read_delete_and_usage(tmp_path):
    size = object_user_files.save_file("dan", "f1", b"hello", base_dir=tmp_path)
    assert size == 5
    assert object_user_files.read_file("dan", "f1", base_dir=tmp_path) == b"hello"
    object_user_files.save_file("dan", "f2", b"world!", base_dir=tmp_path)
    assert object_user_files.usage_bytes("dan", base_dir=tmp_path) == 11
    assert object_user_files.delete_file("dan", "f1", base_dir=tmp_path) is True
    assert object_user_files.delete_file("dan", "f1", base_dir=tmp_path) is False
    with pytest.raises(object_user_files.UserFileNotFoundError):
        object_user_files.read_file("dan", "f1", base_dir=tmp_path)
    with pytest.raises(object_user_files.InvalidUserFileError):
        object_user_files.file_path("../etc", "f1", base_dir=tmp_path)
    with pytest.raises(object_user_files.InvalidUserFileError):
        object_user_files.file_path("dan", "../../secrets", base_dir=tmp_path)


def test_upload_download_share_delete_flow(tmp_path, monkeypatch):
    data_dir = files_env(tmp_path, monkeypatch)
    token, _ = create_identity_session({"user_id": "dan"})
    bearer = [("authorization", f"Bearer {token}")]

    body, content_type = multipart_body("file", "notes.txt", b"file bytes here")
    status, _, uploaded = request(
        "/api/files",
        method="POST",
        body=body,
        headers=bearer + [("content-type", content_type)],
    )
    assert status == 201, uploaded
    file_id = uploaded["file"]["id"]
    assert uploaded["file"]["size"] == "15"
    assert uploaded["file"]["owner_id"] == "dan"

    status, response_headers, payload = raw_request(f"/api/files/{file_id}", headers=bearer)
    assert status == 200
    assert payload == b"file bytes here"
    assert response_headers[b"content-type"] == b"text/plain"

    # Anonymous cannot download a private file.
    status, _, _ = request(f"/api/files/{file_id}")
    assert status == 404  # like a missing file: no oracle for ids

    # Owner shares it; anonymous download works.
    status, _, _ = request(
        f"/collections/files/records/{file_id}",
        method="PUT",
        body=json.dumps({"is_public": "true"}).encode(),
        headers=bearer + [("content-type", "application/json")],
    )
    assert status == 200
    status, _, payload = raw_request(f"/api/files/{file_id}")
    assert status == 200 and payload == b"file bytes here"

    # Another user cannot delete it; the owner can, and bytes go away.
    other_token, _ = create_identity_session({"user_id": "mallory"})
    status, _, _ = request(
        f"/api/files/{file_id}",
        method="DELETE",
        headers=[("authorization", f"Bearer {other_token}")],
    )
    assert status == 404  # like a missing file: no oracle for ids
    status, _, deleted = request(f"/api/files/{file_id}", method="DELETE", headers=bearer)
    assert status == 200 and deleted["deleted"] is True
    assert object_user_files.usage_bytes("dan", base_dir=data_dir) == 0
    status, _, _ = request(f"/api/files/{file_id}", headers=bearer)
    assert status == 404


def test_a_cross_origin_cookie_delete_is_refused_by_the_global_check(tmp_path, monkeypatch):
    """DELETE /api/files/{id} has no cross-origin check of its own (the one
    it had could never run): app() refuses the request for every route, with
    this status and body, before the handler is reached."""
    data_dir = files_env(tmp_path, monkeypatch)
    token, _ = create_identity_session({"user_id": "dan"})
    body, content_type = multipart_body("file", "notes.txt", b"file bytes here")
    status, _, uploaded = request(
        "/api/files", method="POST", body=body,
        headers=[("authorization", f"Bearer {token}"), ("content-type", content_type)],
    )
    assert status == 201, uploaded
    file_id = uploaded["file"]["id"]
    cookie = ("cookie", f"dbbasic_session={token}")

    reached = []
    real_handler = object_server._handle_user_file

    async def spy(*args, **kwargs):
        reached.append(args)
        return await real_handler(*args, **kwargs)

    monkeypatch.setattr(object_server, "_handle_user_file", spy)

    for origin in ([("origin", "https://evil.example.com")], [("referer", "https://evil.example.com/page")]):
        status, _, payload = request(
            f"/api/files/{file_id}", method="DELETE",
            headers=[cookie, ("host", "files.example.com")] + origin,
        )
        assert status == 403
        assert payload == {"status": "error", "error": "Cross-origin cookie request rejected"}
    assert reached == []
    assert object_user_files.read_file("dan", file_id, base_dir=data_dir) == b"file bytes here"
    assert [r["id"] for r in object_records.read_collection_records("files", base_dir=data_dir)] == [file_id]

    # The same cookie from the box's own origin is the owner deleting a file.
    status, _, payload = request(
        f"/api/files/{file_id}", method="DELETE",
        headers=[cookie, ("host", "files.example.com"), ("origin", "https://files.example.com")],
    )
    assert (status, payload) == (200, {"status": "ok", "deleted": True, "file_id": file_id})
    assert len(reached) == 1


def test_upload_respects_quota_and_session(tmp_path, monkeypatch):
    files_env(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.USER_FILES_QUOTA_ENV, "10")
    token, _ = create_identity_session({"user_id": "dan"})
    bearer = [("authorization", f"Bearer {token}")]

    body, content_type = multipart_body("file", "big.txt", b"x" * 11)
    status, _, over = request(
        "/api/files", method="POST", body=body,
        headers=bearer + [("content-type", content_type)],
    )
    assert status == 413 and over["code"] == "quota_exceeded"

    status, _, _ = request(
        "/api/files", method="POST", body=body, headers=[("content-type", content_type)]
    )
    assert status == 401


def test_a_file_whose_record_changes_after_its_gates_is_not_deleted(tmp_path, monkeypatch):
    """The delete is authorized on the record read before the write lock. A
    writer that gives the file to someone else in between (here, from the
    pre-delete hook step, so the interleaving is exact) turns the delete
    into a retryable 409 conflict: neither the record nor the bytes go
    (docs/dron-write-semantics.md S52)."""
    data_dir = files_env(tmp_path, monkeypatch)
    token, _ = create_identity_session({"user_id": "dan"})
    bearer = [("authorization", f"Bearer {token}")]
    body, content_type = multipart_body("file", "notes.txt", b"file bytes here")
    status, _, uploaded = request(
        "/api/files", method="POST", body=body, headers=bearer + [("content-type", content_type)],
    )
    assert status == 201, uploaded
    file_id = uploaded["file"]["id"]

    allowed_by_hook = object_server._delete_allowed_by_hook

    async def give_away_first(send, headers, *, collection, existing):
        object_records.update_collection_record(
            "files", existing["id"], {"owner_id": "mallory"}, base_dir=data_dir, actor="racer")
        return await allowed_by_hook(send, headers, collection=collection, existing=existing)

    monkeypatch.setattr(object_server, "_delete_allowed_by_hook", give_away_first)
    status, _, refused = request(f"/api/files/{file_id}", method="DELETE", headers=bearer)
    assert (status, refused.get("code")) == (409, "conflict"), refused
    assert object_records.get_collection_record("files", file_id, base_dir=data_dir)["owner_id"] == "mallory"
    assert object_user_files.read_file("dan", file_id, base_dir=data_dir) == b"file bytes here"


# --- a file's create is a record create (the write path) --------------------
#
# The upload and WebDAV PUT/COPY create the file's record through the same
# gated function as POST /collections/files/records (object_server
# _gated_create). Before they shared it, a file create skipped the field
# permission and relation.requires steps that a record create, and a file's
# own WebDAV overwrite, ask, and the upload answered with the stored row
# without the read decision every other write answer goes through.


def _files_schema(data_dir, **extra_fields):
    path = data_dir / "schemas" / "files.json"
    schema = json.loads(path.read_text())
    for field in schema["fields"]:
        if field["name"] in extra_fields:
            field.update(extra_fields.pop(field["name"]))
    schema["fields"].extend({"name": name, **spec} for name, spec in extra_fields.items())
    path.write_text(json.dumps(schema))


def _upload(token, extra=()):
    body, content_type = multipart_body("file", "notes.txt", b"file bytes", extra=extra)
    return request(
        "/api/files", method="POST", body=body,
        headers=[("authorization", f"Bearer {token}"), ("content-type", content_type)],
    )


def _stored_files(data_dir):
    return object_records.read_collection_records("files", base_dir=data_dir)


def test_an_upload_asks_field_permissions_like_any_create(tmp_path, monkeypatch):
    data_dir = files_env(tmp_path, monkeypatch)
    _files_schema(data_dir, project_id={"permissions": {"registered": "read"}})
    token, _ = create_identity_session({"user_id": "dan"})

    status, _, refused = _upload(token, extra=[("project_id", "p1")])
    assert (status, refused.get("code"), refused.get("denied_fields")) == (403, "forbidden", ["project_id"])
    assert _stored_files(data_dir) == []
    assert object_user_files.usage_bytes("dan", base_dir=data_dir) == 0

    status, _, uploaded = _upload(token)
    assert status == 201, uploaded


def test_an_upload_asks_relation_requires_like_any_create(tmp_path, monkeypatch):
    """S15 on a file's create: a project the uploader may not read is
    answered like a missing one, and nothing is stored."""
    data_dir = files_env(tmp_path, monkeypatch)
    write_records(data_dir, "projects", "id\tname\towner_id\nmine\tMine\tdan\ntheirs\tTheirs\teve\n")
    (data_dir / "schemas" / "projects.json").write_text(json.dumps(
        {"fields": [{"name": "id"}, {"name": "name"}, {"name": "owner_id"}]}))
    _files_schema(data_dir, project_id={"relation": {"collection": "projects", "requires": "read"}})
    policy = json.loads(json.dumps(FILES_POLICY))
    policy["rules"].append({
        "effect": "allow", "principal": "registered", "actions": ["read"],
        "collection": "projects", "row_filter": {"owner_id": "$user_id"}, "reason": "own projects",
    })
    save_permission_policy(data_dir, policy)
    token, _ = create_identity_session({"user_id": "dan"})

    status, _, refused = _upload(token, extra=[("project_id", "theirs")])
    assert status == 400, refused
    assert "references a missing record" in refused["error"]
    assert _stored_files(data_dir) == []

    status, _, uploaded = _upload(token, extra=[("project_id", "mine")])
    assert status == 201, uploaded


def test_an_upload_answers_with_what_the_uploader_may_read(tmp_path, monkeypatch):
    """A caller allowed to create a file but not to read it gets its id
    (and its URL) and nothing else, as a record create answers."""
    data_dir = files_env(tmp_path, monkeypatch)
    save_permission_policy(data_dir, {
        "access_mode": "role_based",
        "rules": [{
            "effect": "allow", "principal": "registered", "actions": ["create"],
            "collection": "files", "reason": "drop box: upload, never read back",
        }, {
            # without it the owner fallback lets an owner read their own row
            "effect": "deny", "principal": "registered", "actions": ["read"],
            "collection": "files", "reason": "drop box: nobody reads it back",
        }],
    })
    token, _ = create_identity_session({"user_id": "dan"})

    status, _, uploaded = _upload(token)
    assert status == 201, uploaded
    file_id = uploaded["file"]["id"]
    assert uploaded["file"] == {"id": file_id}
    assert uploaded["url"] == f"/api/files/{file_id}"
    assert object_records.get_collection_record("files", file_id, base_dir=data_dir)["owner_id"] == "dan"
