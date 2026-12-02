"""/api/files and /dav/files/ give the same answer for the same file.

Both are ways into the `files` collection, so a policy that refuses an owner
on one must refuse them on the other. They disagreed under a policy with no
rules: the JSON route asked the collection-level question first (no record,
so no owner fallback) and refused the owner, while WebDAV only asked with
the record and let the owner fallback through, so a desktop could list,
read and delete files the policy was meant to close.

Each case below builds a fresh box, makes the same request on both surfaces
against two identical files, and compares the outcome: "ok" (served or
done), "hidden" (answered like a missing file) or "refused" (401/403).

What "the same file" means differs by subject. An owner (with or without an
admin role) addresses their file on both surfaces. A non-owner cannot
address someone else's file through WebDAV at all -- the folder holds only
the caller's own files -- so for them WebDAV must never do more than the
JSON route does, and must leave the owner's file alone.
"""

from __future__ import annotations

import base64
import json
import re

import pytest
from test_object_server import create_identity_session, raw_request, request, save_permission_policy
from test_object_user_files import files_env, multipart_body

import object_api_keys
import object_records
import object_server
import object_user_files

OWNER, OTHER, ADMIN = "dan", "eve", "boss"
USER_ROLES = {ADMIN: ["admin"]}

POLICIES = {
    # "deny-all": no rule grants anything, so only the owner fallback could
    "no_rules": {"access_mode": "role_based", "rules": [], "user_roles": USER_ROLES},
    "allow_read": {
        "access_mode": "role_based",
        "user_roles": USER_ROLES,
        "rules": [
            {
                "effect": "allow",
                "principal": "registered",
                "actions": ["read"],
                "collection": "files",
                "row_filter": {"owner_id": "$user_id"},
                "reason": "own files, read only",
            }
        ],
    },
    "allow_all": {
        "access_mode": "role_based",
        "user_roles": USER_ROLES,
        "rules": [
            {
                "effect": "allow",
                "principal": "registered",
                "actions": ["create", "read", "update", "delete"],
                "collection": "files",
                "reason": "registered users manage files",
            }
        ],
    },
}

MODES = ("enforced", "audit", "off")
SUBJECTS = ("owner", "other", "admin")
VERBS = ("list", "propfind_file", "get", "head", "delete", "put_new", "put_existing", "move", "copy")


def _set_mode(monkeypatch, mode):
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV, raising=False)
    monkeypatch.delenv(object_server.PERMISSION_AUDIT_ENV, raising=False)
    if mode == "enforced":
        monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
        monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    elif mode == "audit":
        monkeypatch.setenv(object_server.PERMISSION_AUDIT_ENV, "true")


def _box(tmp_path, monkeypatch, mode, policy, file_owner):
    data_dir = files_env(tmp_path, monkeypatch)
    monkeypatch.setenv(object_server.WEBDAV_ENABLED_ENV, "true")
    save_permission_policy(data_dir, POLICIES[policy])
    _set_mode(monkeypatch, mode)
    ids = {}
    for name in ("a.txt", "b.txt"):
        stored = object_records.create_collection_record(
            "files",
            {"filename": name, "content_type": "text/plain", "size": "5", "is_public": "false",
             "owner_id": file_owner},
            base_dir=data_dir,
        )
        object_user_files.save_file(file_owner, stored["id"], b"bytes", base_dir=data_dir)
        ids[name] = stored["id"]
    return data_dir, ids


def _key(data_dir, user_id):
    _, token = object_api_keys.create_api_key(user_id, "desk", base_dir=data_dir)
    return token


def _bearer(token):
    return [("authorization", f"Bearer {token}")]


def _dav(path, token, method, body=b"", headers=()):
    raw = base64.b64encode(f"x:{token}".encode()).decode()
    return raw_request(path, method=method, body=body,
                       headers=[("authorization", f"Basic {raw}")] + list(headers))


def _status_outcome(status):
    if 200 <= status < 300:
        return "ok"
    if status == 404:
        return "hidden"
    assert status in (401, 403), status
    return "refused"


def _json(verb, token, file_id, caller):
    """The JSON route's answer for this verb on the file with this id."""
    auth = _bearer(token)
    if verb == "list":
        status, _, payload = request("/collections/files/records", headers=auth)
        if status != 200:
            return _status_outcome(status)
        return "ok" if any(r.get("id") == file_id for r in payload["records"]) else "hidden"
    if verb in ("get", "head", "propfind_file"):
        return _status_outcome(raw_request(f"/api/files/{file_id}", headers=auth)[0])
    if verb == "delete":
        return _status_outcome(raw_request(f"/api/files/{file_id}", method="DELETE", headers=auth)[0])
    if verb == "put_new":
        # an upload takes a signed-in session, not an API key: same person
        session, _ = create_identity_session({"user_id": caller})
        body, content_type = multipart_body("file", "new.txt", b"new")
        status, _, _ = raw_request("/api/files", method="POST", body=body,
                                   headers=_bearer(session) + [("content-type", content_type)])
        return _status_outcome(status)
    if verb in ("put_existing", "move"):
        change = {"size": "3"} if verb == "put_existing" else {"filename": "renamed.txt"}
        status, _, _ = raw_request(
            f"/collections/files/records/{file_id}", method="PUT", body=json.dumps(change).encode(),
            headers=auth + [("content-type", "application/json")],
        )
        return _status_outcome(status)
    if verb == "copy":  # read the file, then store a new one
        read = _json("get", token, file_id, caller)
        return read if read != "ok" else _json("put_new", token, file_id, caller)
    raise AssertionError(verb)


def _webdav(verb, token, name):
    """WebDAV's answer for this verb on the file with this name."""
    if verb == "list":
        status, _, body = _dav("/dav/files/", token, "PROPFIND", headers=[("depth", "1")])
        if status != 207:
            return _status_outcome(status)
        return "ok" if name in re.findall(r"<D:displayname>([^<]*)</D:displayname>", body.decode()) else "hidden"
    if verb == "propfind_file":
        return _status_outcome(_dav(f"/dav/files/{name}", token, "PROPFIND", headers=[("depth", "0")])[0])
    if verb == "get":
        return _status_outcome(_dav(f"/dav/files/{name}", token, "GET")[0])
    if verb == "head":
        return _status_outcome(_dav(f"/dav/files/{name}", token, "HEAD")[0])
    if verb == "delete":
        return _status_outcome(_dav(f"/dav/files/{name}", token, "DELETE")[0])
    if verb == "put_new":
        return _status_outcome(_dav("/dav/files/new.txt", token, "PUT", body=b"new")[0])
    if verb == "put_existing":
        return _status_outcome(_dav(f"/dav/files/{name}", token, "PUT", body=b"new")[0])
    if verb in ("move", "copy"):
        return _status_outcome(_dav(
            f"/dav/files/{name}", token, verb.upper(), headers=[("destination", "/dav/files/renamed.txt")]
        )[0])
    raise AssertionError(verb)


def _answers(tmp_path, monkeypatch, mode, policy, subject, verb):
    file_owner = ADMIN if subject == "admin" else OWNER
    caller = {"owner": OWNER, "other": OTHER, "admin": ADMIN}[subject]
    data_dir, ids = _box(tmp_path, monkeypatch, mode, policy, file_owner)
    token = _key(data_dir, caller)
    json_answer = _json(verb, token, ids["a.txt"], caller)
    dav_answer = _webdav(verb, token, "b.txt")
    return data_dir, ids, json_answer, dav_answer


# What the off and audit modes answer today: the API keys a desktop signs in
# with are not the admin token, so every byte and every write is refused on
# both surfaces. The folder listing is the one place they differ, and did
# before this file existed: WebDAV lists the caller's own file names (no
# bytes) with checks off, while the JSON list asks for the admin token.
UNENFORCED_LISTING_DIFFERS = {"list", "propfind_file"}


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("subject", SUBJECTS)
@pytest.mark.parametrize("policy", sorted(POLICIES))
@pytest.mark.parametrize("mode", MODES)
def test_json_and_webdav_agree(tmp_path, monkeypatch, mode, policy, subject, verb):
    data_dir, ids, json_answer, dav_answer = _answers(tmp_path, monkeypatch, mode, policy, subject, verb)

    if subject == "other":
        # Someone else's file is not in your folder: WebDAV can never reach
        # it, so it must not do more than the JSON route, and the owner's
        # file must come through untouched.
        if verb == "put_new":
            assert dav_answer == json_answer  # a new file of their own
        elif verb == "put_existing":
            pass  # a PUT of that name makes a new file of their own: checked below
        else:
            assert dav_answer in ("hidden", "refused"), (json_answer, dav_answer)
            if json_answer == "refused" and mode == "enforced":
                assert dav_answer == "refused"  # the same collection-level refusal
        assert object_user_files.read_file(OWNER, ids["b.txt"], base_dir=data_dir) == b"bytes"
        [record] = [r for r in object_records.read_collection_records("files", base_dir=data_dir)
                    if r["id"] == ids["b.txt"]]
        assert record["filename"] == "b.txt" and record["owner_id"] == OWNER
        return

    if mode != "enforced" and verb in UNENFORCED_LISTING_DIFFERS:
        assert (json_answer, dav_answer) == ("refused", "ok")
        return
    assert dav_answer == json_answer, f"JSON said {json_answer}, WebDAV said {dav_answer}"


def _expected_enforced(policy, subject, verb):
    """The answer both surfaces give under enforcement, by the documented rule:
    a request is decided at the collection level first, with no record and
    so no owner fallback; only a caller who passes that question is decided
    on the file itself."""
    if subject == "admin" or policy == "allow_all":
        return "ok"
    if policy == "no_rules":
        return "refused"
    # allow_read: reads of your own file only
    return "ok" if verb in ("list", "propfind_file", "get", "head") else "refused"


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("subject", ("owner", "admin"))
@pytest.mark.parametrize("policy", sorted(POLICIES))
def test_enforced_answers_follow_the_documented_rule(tmp_path, monkeypatch, policy, subject, verb):
    data_dir, ids, json_answer, dav_answer = _answers(tmp_path, monkeypatch, "enforced", policy, subject, verb)
    expected = _expected_enforced(policy, subject, verb)
    assert (json_answer, dav_answer) == (expected, expected)
    if expected != "ok" and verb in ("delete", "move", "put_existing"):
        # the refused write changed nothing on either surface
        rows = {r["id"]: r for r in object_records.read_collection_records("files", base_dir=data_dir)}
        assert rows[ids["a.txt"]]["filename"] == "a.txt" and rows[ids["b.txt"]]["filename"] == "b.txt"
        owner = ADMIN if subject == "admin" else OWNER
        assert object_user_files.read_file(owner, ids["b.txt"], base_dir=data_dir) == b"bytes"


@pytest.mark.parametrize("method", ("MKCOL", "LOCK", "UNLOCK"))
@pytest.mark.parametrize("policy", sorted(POLICIES))
def test_unsupported_verbs_are_refused_the_same_way_under_any_policy(tmp_path, monkeypatch, policy, method):
    data_dir, _ = _box(tmp_path, monkeypatch, "enforced", policy, OWNER)
    status, _, _ = _dav("/dav/files/a.txt", _key(data_dir, OWNER), method)
    assert status == 405


def test_a_refused_folder_is_a_refusal_not_an_empty_listing(tmp_path, monkeypatch):
    """A sync client that is shown an empty folder deletes its local copies;
    one that is refused keeps them. The JSON list refuses with 403 too."""
    data_dir, _ = _box(tmp_path, monkeypatch, "enforced", "no_rules", OWNER)
    token = _key(data_dir, OWNER)
    for path, depth in (("/dav/files/", "1"), ("/dav/", "infinity")):
        status, _, _ = _dav(path, token, "PROPFIND", headers=[("depth", depth)])
        assert status == 403
    status, _, _ = request("/collections/files/records", headers=_bearer(token))
    assert status == 403
