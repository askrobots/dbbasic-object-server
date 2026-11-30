"""Taking access away: a non-active user fails authentication on every path,
and offboarding is one admin call.

Why it matters: a simulated company disabled a departing employee
(`object_identity.set_user_status(..., "disabled")`) and found that their
existing API key still answered 200, that the admin route would mint them a
NEW key that also worked, and that their sessions kept working -- status was
checked only when a session was minted, never when a credential was
presented. There was also no HTTP route to change a user's roles or status, so
the tester edited users.tsv in-process. Everything here goes through the real
ASGI app with permission enforcement on.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records

import object_api_keys
import object_identity
import object_ops_log
import object_server

REPO = Path(__file__).resolve().parents[1]

POLICY = {
    "access_mode": "role_based",
    "admin_roles": ["admin"],
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "notes", "reason": "every signed-in user reads notes"},
        {"effect": "allow", "principal": "role:staff", "actions": ["create"],
         "collection": "notes", "reason": "staff write notes"},
        {"effect": "deny", "principal": "owner_fallback", "actions": ["update", "delete"],
         "collection": "notes", "reason": "notes are not edited in these tests"},
    ],
}


@pytest.fixture
def data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    write_records(data, "notes", "id\ttitle\nn1\thello\n")
    schema = data / "schemas" / "notes.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(json.dumps({"fields": [{"name": "id"}, {"name": "title"}]}))
    save_permission_policy(data, POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    for name in (object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV, object_server.SESSION_ADMIN_GATES_ENV,
                 object_server.PERMISSION_TRUST_HEADERS_ENV):
        monkeypatch.delenv(name, raising=False)
    return data


def call(method, path, body=None, token=None, admin=False, headers=()):
    sent = list(headers)
    if admin:
        sent.append(("authorization", f"Token {TEST_ADMIN_TOKEN}"))
    elif token:
        sent.append(("authorization", f"Bearer {token}"))
    raw = b""
    if body is not None:
        raw = json.dumps(body).encode()
        sent.append(("content-type", "application/json"))
    status, _, payload = request(path, method=method, body=raw, headers=sent)
    return status, payload


def add_user(user_id, roles=()):
    status, payload = call("POST", "/identity/users", {"user_id": user_id, "roles": list(roles)}, admin=True)
    assert status == 201, payload


def new_key(user_id):
    status, payload = call("POST", f"/identity/users/{user_id}/api-keys", {"name": "laptop"}, admin=True)
    assert status == 200, payload
    return payload["token"]


def new_session(user_id):
    status, payload = call("POST", "/identity/sessions", {"user_id": user_id}, admin=True)
    assert status == 201, payload
    return payload["token"]


def who(token):
    status, payload = call("GET", "/identity", token=token)
    assert status == 200
    return payload["subject"]["user_id"], payload["auth"]["method"]


def reads_notes(token):
    status, _ = call("GET", "/collections/notes/records", token=token)
    return status == 200


def age_identity_files(data):
    """Push identity files' mtimes into the past so the stat caches keep their
    parse (a file younger than the racy window is never cached), making the
    invalidation tests below exercise a warm cache, not a cold one."""
    old = time.time() - 600
    for path in (data / "identity").glob("*.tsv"):
        os.utime(path, (old, old))


# ---- every credential path refuses a non-active user ---------------------

def test_disabling_a_user_stops_their_existing_api_key_and_session(data):
    add_user("bob", ["staff"])
    key, session = new_key("bob"), new_session("bob")
    assert reads_notes(key) and reads_notes(session)

    status, result = call("PUT", "/identity/users/bob/status", {"status": "disabled"}, admin=True)
    assert status == 200, result
    assert result["user"]["status"] == "disabled"
    assert result["sessions_revoked"] == 1 and result["api_keys_revoked"] == 1

    for token in (key, session):
        assert who(token) == (None, "anonymous")
        assert not reads_notes(token)
        status, _ = call("POST", "/collections/notes/records", {"title": "x"}, token=token)
        assert status in (401, 403)


def test_a_disable_written_by_another_process_stops_credentials_on_the_next_request(data):
    """The disable is checked at resolution, not only revoked: a status edited
    into users.tsv by another process (no revocation, no in-process cache
    drop) must lock the user out on the very next request, warm caches and all.
    "paused" is a status this code does not know -- unknown means not active."""
    add_user("bob", ["staff"])
    key, session = new_key("bob"), new_session("bob")
    age_identity_files(data)
    assert reads_notes(key) and reads_notes(session)  # caches now warm

    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        path = Path(sys.argv[1])
        text = path.read_text()
        assert "\\tactive\\t" in text
        path.write_text(text.replace("\\tactive\\t", "\\tpaused\\t"))  # same size, in place
        """
    )
    users = data / "identity" / "users.tsv"
    subprocess.run([sys.executable, "-c", script, str(users)], check=True)

    assert who(key) == (None, "anonymous")
    assert who(session) == (None, "anonymous")
    status, user = call("GET", "/identity/users/bob", admin=True)
    assert status == 200 and user["user"]["status"] == "paused"  # listed, not vanished

    # and the operator can put it right through the API
    status, _ = call("PUT", "/identity/users/bob/status", {"status": "active"}, admin=True)
    assert status == 200


def test_a_session_revoked_by_another_process_stops_on_the_next_request(data):
    add_user("bob")
    session = new_session("bob")
    age_identity_files(data)
    assert who(session) == ("bob", "session_token")
    script = textwrap.dedent(
        """
        import sys
        sys.path.insert(0, sys.argv[2])
        import object_identity
        print(object_identity.revoke_user_sessions("bob", base_dir=sys.argv[1]))
        """
    )
    out = subprocess.run([sys.executable, "-c", script, str(data), str(REPO)],
                         check=True, capture_output=True, text=True)
    assert out.stdout.strip() == "1"
    assert who(session) == (None, "anonymous")


def test_a_user_row_that_does_not_parse_fails_closed(data):
    """A broken row used to vanish from _read_users, and a vanished user reads
    as "unknown", which ad hoc sessions treat as allowed."""
    add_user("bob", ["staff"])
    key, session = new_key("bob"), new_session("bob")
    users = data / "identity" / "users.tsv"
    lines = users.read_text().splitlines()
    header = lines[0].split("\t")
    row = lines[1].split("\t")
    row[header.index("created_at")] = "not-a-timestamp"
    users.write_text("\n".join([lines[0], "\t".join(row)]) + "\n")

    assert who(key) == (None, "anonymous")
    assert who(session) == (None, "anonymous")
    status, payload = call("POST", "/identity/sessions", {"user_id": "bob"}, admin=True)
    assert status == 400 and "not active" in payload["error"]
    status, payload = call("POST", "/identity/users/bob/api-keys", {"name": "x"}, admin=True)
    assert status == 400 and "not active" in payload["error"]


def test_a_non_active_user_is_issued_no_new_key_or_session(data):
    add_user("bob")
    for status_value in ("disabled", "pending"):
        call("PUT", "/identity/users/bob/status", {"status": status_value}, admin=True)
        status, payload = call("POST", "/identity/users/bob/api-keys", {"name": "new"}, admin=True)
        assert status == 400 and "not active" in payload["error"]
        assert "token" not in payload
        status, payload = call("POST", "/identity/sessions", {"user_id": "bob"}, admin=True)
        assert status == 400 and "not active" in payload["error"]
    assert object_api_keys.list_api_keys("bob", base_dir=data) == []


def test_re_enabling_restores_the_person_not_their_old_credentials(data):
    add_user("bob", ["staff"])
    key, session = new_key("bob"), new_session("bob")
    call("PUT", "/identity/users/bob/status", {"status": "disabled"}, admin=True)
    status, result = call("PUT", "/identity/users/bob/status", {"status": "active"}, admin=True)
    assert status == 200 and result["sessions_revoked"] == 0 and result["api_keys_revoked"] == 0

    assert who(key) == (None, "anonymous")
    assert who(session) == (None, "anonymous")
    assert who(new_key("bob")) == ("bob", "api_key")


def test_trusted_headers_cannot_assert_a_disabled_user(data, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    add_user("bob", ["staff"])
    asserted = [("x-dbbasic-user-id", "bob")]
    status, payload = call("GET", "/identity", headers=asserted)
    assert payload["subject"]["user_id"] == "bob"
    call("PUT", "/identity/users/bob/status", {"status": "disabled"}, admin=True)
    status, payload = call("GET", "/identity", headers=asserted)
    assert payload["subject"]["user_id"] is None and payload["auth"]["method"] == "anonymous"


def test_required_known_users_refuses_credentials_for_a_user_with_no_row(data, monkeypatch):
    """Ad hoc credentials for unregistered ids stay allowed by default (gateway
    sessions are documented); DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS now refuses
    them at presentation too, so deleting a row cannot leave its keys alive."""
    _meta, key = object_api_keys.create_api_key("ghost", "x", base_dir=data)
    session = new_session("ghost")
    assert who(key) == ("ghost", "api_key") and who(session) == ("ghost", "session_token")

    monkeypatch.setenv(object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV, "true")
    assert who(key) == (None, "anonymous")
    assert who(session) == (None, "anonymous")
    status, _ = call("POST", "/identity/users/ghost/api-keys", {"name": "y"}, admin=True)
    assert status == 404


# ---- offboarding and the admin user routes --------------------------------

def test_offboarding_disables_revokes_everything_and_clears_roles_in_one_call(data):
    add_user("bob", ["staff", "manager"])
    keys = [new_key("bob"), new_key("bob")]
    sessions = [new_session("bob"), new_session("bob")]
    add_user("carol", ["staff"])
    carol = new_key("carol")

    status, result = call("POST", "/identity/users/bob/offboard",
                          {"clear_roles": True, "reason": "left the company"}, admin=True)
    assert status == 200, result
    assert result["status"] == "ok"
    assert result["user"]["user_id"] == "bob"
    assert result["user"]["status"] == "disabled" and result["user"]["roles"] == []
    assert result["sessions_revoked"] == 2 and result["api_keys_revoked"] == 2
    assert result["roles_cleared"] == ["staff", "manager"]

    for token in keys + sessions:
        assert who(token) == (None, "anonymous")
    assert object_api_keys.list_api_keys("bob", base_dir=data) == []
    assert all(s["revoked_at"] for s in object_identity.list_sessions(base_dir=data) if s["user_id"] == "bob")
    assert who(carol) == ("carol", "api_key")  # nobody else is touched

    [line] = object_ops_log.read_events(base_dir=data, kind="auth", event="user_offboarded")
    assert line["identifier"] == "bob" and line["auth_method"] == "admin_token"
    assert "roles_cleared=staff,manager" in line["label"]
    assert "sessions_revoked=2 api_keys_revoked=2" in line["label"]
    assert "reason=left the company" in line["label"]

    # idempotent: a second offboard succeeds and revokes nothing
    status, again = call("POST", "/identity/users/bob/offboard", admin=True)
    assert status == 200 and again["sessions_revoked"] == 0 and again["api_keys_revoked"] == 0


def test_offboarding_keeps_roles_unless_asked(data):
    add_user("bob", ["staff"])
    status, result = call("POST", "/identity/users/bob/offboard", {}, admin=True)
    assert status == 200 and result["user"]["roles"] == ["staff"] and result["roles_cleared"] == []


def test_removing_a_role_revokes_the_sessions_that_carry_it(data):
    """Sessions stamp roles at mint; API keys read them live. A session minted
    while bob was staff would stay staff after the role was removed."""
    add_user("bob", ["staff"])
    key, session = new_key("bob"), new_session("bob")
    status, _ = call("POST", "/collections/notes/records", {"title": "a"}, token=session)
    assert status == 201

    # granting a role signs nobody out
    status, result = call("PUT", "/identity/users/bob/roles", {"roles": ["staff", "member"]}, admin=True)
    assert status == 200 and result["sessions_revoked"] == 0
    assert who(session) == ("bob", "session_token")

    status, result = call("PUT", "/identity/users/bob/roles", {"roles": ["member"]}, admin=True)
    assert status == 200 and result["user"]["roles"] == ["member"] and result["sessions_revoked"] == 1
    assert who(session) == (None, "anonymous")
    status, _ = call("POST", "/collections/notes/records", {"title": "b"}, token=key)
    assert status == 403  # the key is still bob, without staff
    assert who(key) == ("bob", "api_key")
    [line] = object_ops_log.read_events(base_dir=data, kind="auth", event="user_roles_set", limit=1)
    assert line["identifier"] == "bob" and "roles=member" in line["label"]


@pytest.mark.parametrize(
    "path,body",
    [
        ("/identity/users/bob/status", {"status": "disabled"}),
        ("/identity/users/bob/roles", {"roles": ["admin"]}),
        ("/identity/users/bob/offboard", {"clear_roles": True}),
    ],
)
def test_the_admin_user_routes_refuse_everyone_but_an_admin(data, monkeypatch, path, body):
    add_user("bob", ["staff"])
    add_user("mallory", ["staff"])
    bob_key, bob_session = new_key("bob"), new_session("bob")
    mallory_key, mallory_session = new_key("mallory"), new_session("mallory")
    before = object_identity.get_user("bob", base_dir=data)

    attempts = [
        (None, False), (bob_key, False), (bob_session, False),
        (mallory_key, False), (mallory_session, False), ("wrong-admin-token", False),
    ]
    for token, _ in attempts:
        status, payload = call("PUT", path, body, token=token)
        assert status == 401, (token, payload)
    # an ordinary session stays refused with session admin gates on, too
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    status, _ = call("PUT", path, body, token=mallory_session)
    assert status == 401
    # no admin token configured and no session gates: closed, not open
    monkeypatch.delenv(object_server.SESSION_ADMIN_GATES_ENV)
    monkeypatch.delenv(object_server.ADMIN_TOKEN_ENV)
    status, _ = call("PUT", path, body, token=bob_session)
    assert status == 403

    assert object_identity.get_user("bob", base_dir=data) == before
    assert who(bob_key) == ("bob", "api_key")
    assert len(object_api_keys.list_api_keys("bob", base_dir=data)) == 1
    assert not object_ops_log.read_events(base_dir=data, kind="auth", event="user_offboarded")


def test_an_admin_session_can_offboard_and_is_named_in_the_audit_line(data, monkeypatch):
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    add_user("ada", ["admin"])
    add_user("bob", ["staff"])
    ada = new_session("ada")
    status, result = call("POST", "/identity/users/bob/offboard", {}, token=ada)
    assert status == 200, result
    [line] = object_ops_log.read_events(base_dir=data, kind="auth", event="user_offboarded")
    assert line["user_id"] == "ada" and line["auth_method"] == "admin_session"

    # and an admin who is disabled loses the admin gate with everything else
    object_identity.set_user_status("ada", "disabled", base_dir=data)
    status, _ = call("POST", "/identity/users/bob/offboard", {}, token=ada)
    assert status == 401


@pytest.mark.parametrize(
    "method,path,body,expected",
    [
        ("PUT", "/identity/users/bob/status", {}, 400),
        ("PUT", "/identity/users/bob/status", {"status": "suspended"}, 400),
        ("PUT", "/identity/users/bob/status", {"status": "disabled", "roles": []}, 400),
        ("PUT", "/identity/users/bob/roles", {}, 400),
        ("PUT", "/identity/users/bob/roles", {"roles": "admin"}, 400),
        ("PUT", "/identity/users/bob/roles", {"role": ["admin"]}, 400),
        ("POST", "/identity/users/bob/offboard", {"clear_roles": "yes"}, 400),
        ("POST", "/identity/users/bob/offboard", {"revoke": False}, 400),
        ("GET", "/identity/users/bob/offboard", None, 405),
        ("DELETE", "/identity/users/bob/status", None, 405),
        ("PUT", "/identity/users/nobody/status", {"status": "disabled"}, 404),
        ("POST", "/identity/users/nobody/offboard", {}, 404),
    ],
)
def test_the_admin_user_routes_refuse_bad_requests_without_changing_anything(data, method, path, body, expected):
    add_user("bob", ["staff"])
    key = new_key("bob")
    status, payload = call(method, path, body, admin=True)
    assert status == expected, payload
    assert object_identity.get_user("bob", base_dir=data)["status"] == "active"
    assert object_identity.get_user("bob", base_dir=data)["roles"] == ["staff"]
    assert who(key) == ("bob", "api_key")


def test_set_user_status_in_process_also_revokes(data):
    """The in-process call the tester used is the same operation as the route."""
    add_user("bob")
    key, session = new_key("bob"), new_session("bob")
    object_identity.set_user_status("bob", "disabled", base_dir=data)
    object_identity.set_user_status("bob", "active", base_dir=data)
    assert who(key) == (None, "anonymous") and who(session) == (None, "anonymous")
