"""A credential never carries more than its user currently has.

Sessions used to copy the user's roles when they were minted, and every
permission check read that copy. So a role removed by anything but the roles
route (another process, a hand edit) left a session admin until it expired,
and a user deleted from users.tsv kept a working session with all of their
old roles. In the other direction a granted role needed a new sign-in. API
keys never copied roles, but a deleted user's key went on authenticating as
that user id.

Now the session's roles are read from the user's row on every request (the
same stat-cached parse that already checked the user was active), a disabled
or deleted user's session and key are ended when presented, and a users file
that is missing altogether is "cannot check" (503 under enforcement), not
"everyone was deleted". Remote identity-source users have no local session:
their roles are the upstream's answer, bounded by its cache TTL.

Everything runs through the ASGI app, with enforcement on and off.
"""

import json
import os
import subprocess
import sys
import textwrap
import time
from dataclasses import replace
from pathlib import Path

import pytest

from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records

import object_api_keys
import object_identity
import object_identity_sources
import object_server
import object_signup

REPO = Path(__file__).resolve().parents[1]

POLICY = {
    "access_mode": "role_based",
    "admin_roles": ["admin"],
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "notes", "reason": "every signed-in user reads notes"},
        {"effect": "allow", "principal": "role:staff", "actions": ["create"],
         "collection": "notes", "reason": "staff write notes"},
    ],
}


@pytest.fixture(params=[True, False], ids=["enforced", "unenforced"])
def data(request, tmp_path, monkeypatch):
    data = tmp_path / "data"
    write_records(data, "notes", "id\ttitle\nn1\thello\n")
    schema = data / "schemas" / "notes.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(json.dumps({"fields": [{"name": "id"}, {"name": "title"}]}))
    save_permission_policy(data, POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true" if request.param else "false")
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    for name in (object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV, object_server.PERMISSION_TRUST_HEADERS_ENV,
                 object_identity_sources.IDENTITY_VERIFY_URL_ENV):
        monkeypatch.delenv(name, raising=False)
    return data


def enforced():
    return os.environ.get(object_server.PERMISSION_ENFORCEMENT_ENV) == "true"


def call(method, path, body=None, token=None, admin=False):
    sent = []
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


def add_user(user_id, roles=(), email=None):
    body = {"user_id": user_id, "roles": list(roles)}
    if email:
        body["email"] = email
    status, payload = call("POST", "/identity/users", body, admin=True)
    assert status == 201, payload


def new_session(user_id, **extra):
    status, payload = call("POST", "/identity/sessions", {"user_id": user_id, **extra}, admin=True)
    assert status == 201, payload
    return payload["token"]


def new_key(user_id):
    status, payload = call("POST", f"/identity/users/{user_id}/api-keys", {"name": "laptop"}, admin=True)
    assert status == 200, payload
    return payload["token"]


def who(token):
    """(user_id, roles) the server sees for a credential."""
    status, payload = call("GET", "/identity", token=token)
    assert status == 200, payload
    return payload["subject"]["user_id"], payload["subject"]["roles"]


def is_admin(token):
    """The session-admin gate (DBBASIC_ENABLE_SESSION_ADMIN_GATES)."""
    status, _ = call("GET", "/identity/users", token=token)
    assert status in (200, 401), status
    return status == 200


def can_create(data, token):
    """Under enforcement only role:staff may create a note."""
    status, _ = call("POST", "/collections/notes/records", {"title": "x"}, token=token)
    if enforced():
        assert status in (201, 401, 403), status
    return status == 201


def change_user(data, **fields):
    """A write to users.tsv that is not the roles or status route: no
    revocation, as another process or a hand edit would leave it."""
    object_identity._update_user("bob", lambda user: replace(user, **fields), base_dir=data, now=None)


def delete_row(data, user_id="bob"):
    path = object_identity.users_path(data)
    object_identity._write_users(path, [u for u in object_identity._read_users(path) if u.user_id != user_id])


def stored_session(data, token):
    wanted = object_identity.hash_token(token)
    [row] = [s for s in object_identity._read_sessions(object_identity.sessions_path(data)) if s.token_hash == wanted]
    return row


def key_ids(data, user_id="bob"):
    return [k["key_id"] for k in object_api_keys.list_api_keys(user_id, base_dir=data)]


def age_identity_files(data):
    old = time.time() - 600
    for path in (data / "identity").glob("*.tsv"):
        os.utime(path, (old, old))


# ---- the dangerous direction: removing access -----------------------------

def test_a_role_removed_outside_the_roles_route_leaves_the_session_on_the_next_request(data):
    """Before: the session stayed staff and admin until it expired."""
    add_user("bob", ["staff", "admin"])
    session, key = new_session("bob"), new_key("bob")
    assert who(session) == ("bob", ["staff", "admin"]) and is_admin(session)
    if enforced():
        assert can_create(data, session)

    change_user(data, roles=("member",))

    for token in (session, key):
        assert who(token) == ("bob", ["member"])
        assert not is_admin(token)
        assert not can_create(data, token)
    # still signed in, just without the roles
    assert not stored_session(data, session).revoked_at


def test_a_role_removed_by_another_process_is_seen_through_a_warm_cache(data):
    add_user("bob", ["staff", "admin"])
    session = new_session("bob")
    age_identity_files(data)
    assert is_admin(session)  # caches now hold the parse
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        path = Path(sys.argv[1])
        text = path.read_text()
        old = '""admin""'  # the roles JSON, csv-quoted
        assert old in text
        path.write_text(text.replace(old, '""xxxxx""'))  # same size, in place
        """
    )
    subprocess.run([sys.executable, "-c", script, str(object_identity.users_path(data))], check=True)
    assert who(session) == ("bob", ["staff", "xxxxx"])
    assert not is_admin(session)


def test_the_roles_route_still_signs_out_sessions_holding_a_removed_role(data):
    """Unchanged: PUT .../roles revokes sessions carrying a removed role."""
    add_user("bob", ["staff", "admin"])
    session, key = new_session("bob"), new_key("bob")
    status, result = call("PUT", "/identity/users/bob/roles", {"roles": ["member"]}, admin=True)
    assert status == 200 and result["sessions_revoked"] == 1
    assert who(session) == (None, [])
    assert who(key) == ("bob", ["member"])


def test_a_disabled_user_loses_session_and_key_and_re_enabling_does_not_bring_them_back(data):
    """Before: refused while disabled, but a disable written by another
    process revoked nothing, so re-enabling restored the old session (with
    its old roles) and the old key."""
    add_user("bob", ["staff", "admin"])
    session, key = new_session("bob"), new_key("bob")

    change_user(data, status="disabled")
    for token in (session, key):
        assert who(token) == (None, [])
        assert not is_admin(token)
        assert not can_create(data, token)
    assert stored_session(data, session).revoked_at
    assert key_ids(data) == []

    change_user(data, status="active")
    assert who(session) == (None, []) and who(key) == (None, [])
    assert who(new_session("bob")) == ("bob", ["staff", "admin"])


def test_the_status_route_still_revokes_everything(data):
    add_user("bob", ["staff"])
    session, key = new_session("bob"), new_key("bob")
    status, result = call("PUT", "/identity/users/bob/status", {"status": "disabled"}, admin=True)
    assert status == 200 and result["sessions_revoked"] == 1 and result["api_keys_revoked"] == 1
    assert who(session) == (None, []) and who(key) == (None, [])


def test_a_deleted_user_loses_session_and_key_and_re_creating_does_not_bring_them_back(data):
    """Before: a session kept every old role (admin included) and the key
    stayed signed in as the user id with no roles."""
    add_user("bob", ["staff", "admin"])
    session, key = new_session("bob"), new_key("bob")

    delete_row(data)
    for token in (session, key):
        assert who(token) == (None, [])
        assert not is_admin(token)
        assert not can_create(data, token)
    assert stored_session(data, session).revoked_at
    assert key_ids(data) == []

    add_user("bob", ["staff", "admin"])
    assert who(session) == (None, []) and who(key) == (None, [])


def test_a_user_deleted_by_hand_cannot_be_re_created_over_a_session_nobody_presented(data):
    """Nothing presents the session between the delete and the re-create, so it
    is not ended at first use. It used to come back as the new user (with the
    new row's roles); now the re-create is refused while it is signed in, and
    clearing the id ends it."""
    add_user("bob", ["staff", "admin"])
    session = new_session("bob")
    delete_row(data)
    status, payload = call("POST", "/identity/users", {"user_id": "bob", "roles": []}, admin=True)
    assert status == 400 and "1 session(s) still signed in" in payload["error"], payload
    object_identity.clear_leftover_credentials("bob", base_dir=data)
    add_user("bob", [])
    assert who(session) == (None, [])


def test_a_row_that_does_not_parse_refuses_without_ending_anything(data):
    """A hand-edit typo: refused (as before), but the session and key are not
    destroyed, so fixing the row restores them."""
    add_user("bob", ["staff"])
    session, key = new_session("bob"), new_key("bob")
    users = object_identity.users_path(data)
    good = users.read_text()
    lines = good.splitlines()
    header, row = lines[0].split("\t"), lines[1].split("\t")
    row[header.index("created_at")] = "not-a-timestamp"
    users.write_text("\n".join([lines[0], "\t".join(row)]) + "\n")

    assert who(session) == (None, []) and who(key) == (None, [])
    assert not stored_session(data, session).revoked_at
    assert len(key_ids(data)) == 1

    users.write_text(good)
    assert who(session) == ("bob", ["staff"]) and who(key) == ("bob", ["staff"])


def test_a_missing_users_file_is_unavailable_not_every_user_deleted(data):
    """Bound credentials with no users.tsv at all: 503 under enforcement (the
    identity_store_unavailable answer), no credential when not enforced --
    and nothing is revoked, so restoring the file restores everyone."""
    add_user("bob", ["staff"])
    session, key = new_session("bob"), new_key("bob")
    users = object_identity.users_path(data)
    users.rename(users.with_name("users.tsv.bak"))

    for token in (session, key):
        status, payload = call("GET", "/collections/notes/records", token=token)
        if enforced():
            assert status == 503 and payload["code"] == "identity_store_unavailable", payload
        else:
            assert who(token) == (None, [])
    assert not stored_session(data, session).revoked_at
    assert len(key_ids(data)) == 1

    users.with_name("users.tsv.bak").rename(users)
    assert who(session) == ("bob", ["staff"]) and who(key) == ("bob", ["staff"])


def test_an_unreadable_users_file_still_answers_503_under_enforcement(data):
    add_user("bob", ["staff"])
    session, key = new_session("bob"), new_key("bob")
    users = object_identity.users_path(data)
    users.unlink()
    users.mkdir()
    for token in (session, key):
        status, payload = call("GET", "/collections/notes/records", token=token)
        if enforced():
            assert status == 503 and payload["code"] == "identity_store_unavailable"
        else:
            assert who(token) == (None, [])


def test_a_password_reset_by_link_ends_sessions_but_not_keys(data):
    """Unchanged, recorded here: a reset link revokes every session; API keys
    are left alone (a key is not the password)."""
    add_user("bob", ["staff"], email="bob@example.org")
    session, key = new_session("bob"), new_key("bob")
    link = object_signup.issue_token(object_signup.PASSWORD_RESET, "bob", "bob@example.org", base_dir=data)
    assert object_signup.reset_password(link, "a-long-new-password-1", base_dir=data) is not None
    assert who(session) == (None, [])
    assert who(key) == ("bob", ["staff"])


def test_an_admin_password_change_ends_sessions_but_not_keys(data):
    """Decided since: setting a password through the admin route ends the
    user's sessions like a reset link does, and leaves keys alone
    (tests/test_password_change_ends_sessions.py covers every path)."""
    add_user("bob", ["staff"])
    session, key = new_session("bob"), new_key("bob")
    status, _ = call("POST", "/identity/users/bob/password", {"password": "a-long-new-password-2"}, admin=True)
    assert status == 200
    assert who(session) == (None, [])
    assert who(key) == ("bob", ["staff"])


# ---- the annoying direction: granting access ------------------------------

def test_a_granted_role_applies_without_signing_in_again(data):
    """Before: the session kept ["member"] until the next sign-in."""
    add_user("bob", ["member"])
    session, key = new_session("bob"), new_key("bob")
    assert not is_admin(session)

    status, result = call("PUT", "/identity/users/bob/roles", {"roles": ["member", "staff", "admin"]}, admin=True)
    assert status == 200 and result["sessions_revoked"] == 0
    for token in (session, key):
        assert who(token) == ("bob", ["member", "staff", "admin"])
    assert is_admin(session)
    if enforced():
        assert can_create(data, session) and can_create(data, key)

    change_user(data, roles=("member", "auditor"))  # another process
    assert who(session) == ("bob", ["member", "auditor"])


def test_the_own_session_route_shows_the_current_roles(data):
    add_user("bob", ["member"])
    session = new_session("bob")
    change_user(data, roles=("member", "staff"))
    status, payload = call("GET", "/identity/session", token=session)
    assert status == 200 and payload["session"]["roles"] == ["member", "staff"]


# ---- sessions minted with explicit roles, ad hoc users, older rows ---------

def test_an_explicit_role_session_keeps_its_narrower_roles_capped_by_the_user(data):
    add_user("bob", ["staff", "admin"])
    narrow = new_session("bob", roles=["staff"])
    wide = new_session("bob", roles=["staff", "admin", "superuser"])
    assert who(narrow) == ("bob", ["staff"])  # a narrowed session is not widened
    assert who(wide) == ("bob", ["staff", "admin"])  # never more than the user has

    change_user(data, roles=("staff",))
    assert who(narrow) == ("bob", ["staff"])
    assert who(wide) == ("bob", ["staff"]) and not is_admin(wide)

    change_user(data, roles=("staff", "admin", "superuser"))
    assert who(wide) == ("bob", ["staff", "admin", "superuser"])

    delete_row(data)
    assert who(narrow) == (None, []) and who(wide) == (None, [])


def test_an_ad_hoc_session_for_an_unregistered_id_keeps_its_roles(data):
    """Unchanged: a gateway session for a user id with no row has nothing to
    compare against, so it keeps the roles it was minted with -- and a key
    for such an id keeps working. A user row is not created under them: the
    create is refused while they are live (see create_user's leftovers)."""
    session = new_session("ghost", roles=["staff", "admin"])
    _meta, key = object_api_keys.create_api_key("ghost", "x", base_dir=data)
    assert who(session) == ("ghost", ["staff", "admin"])
    assert who(key) == ("ghost", [])

    status, payload = call("POST", "/identity/users", {"user_id": "ghost", "roles": ["staff"]}, admin=True)
    assert status == 400, payload
    assert who(session) == ("ghost", ["staff", "admin"])


def test_required_known_users_still_refuses_ad_hoc_credentials(data, monkeypatch):
    session = new_session("ghost", roles=["staff"])
    _meta, key = object_api_keys.create_api_key("ghost", "x", base_dir=data)
    monkeypatch.setenv(object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV, "true")
    assert who(session) == (None, []) and who(key) == (None, [])


def _strip_column(path, column):
    lines = path.read_text().splitlines()
    header = lines[0].split("\t")
    at = header.index(column)
    rows = [line.split("\t") for line in lines]
    path.write_text("\n".join("\t".join(r[:at] + r[at + 1:]) for r in rows) + "\n")


def test_a_session_row_from_before_this_change_is_capped_by_the_user(data):
    """A sessions.tsv written by an older server has no roles_from column. Its
    rows are capped by the user's current roles; a deleted user's old row
    keeps its stored roles (it cannot tell "deleted" from "never registered")
    until it expires, as before."""
    add_user("bob", ["staff", "admin"])
    session = new_session("bob")
    _strip_column(object_identity.sessions_path(data), "roles_from")
    assert stored_session(data, session).roles_from == ""

    change_user(data, roles=("staff",))
    assert who(session) == ("bob", ["staff"]) and not is_admin(session)
    change_user(data, roles=("staff", "admin"))
    assert who(session) == ("bob", ["staff", "admin"])  # capped, not live: back within what it had

    change_user(data, roles=("staff", "admin", "auditor"))
    assert who(session) == ("bob", ["staff", "admin"])  # an older row is not widened

    delete_row(data)
    assert who(session) == ("bob", ["staff", "admin"])


def test_an_api_key_row_from_before_this_change_keeps_the_old_deleted_user_rule(data):
    add_user("bob", ["staff"])
    key = new_key("bob")
    _strip_column(object_api_keys.api_keys_path(data), "user_bound")
    delete_row(data)
    assert who(key) == ("bob", [])  # as before this change: no roles, still the user id


def test_an_unknown_roles_from_value_is_the_strictest_binding(data):
    add_user("bob", ["staff"])
    session = new_session("bob", roles=["staff", "admin"])
    path = object_identity.sessions_path(data)
    path.write_text(path.read_text().replace("\tsession\n", "\tsomething-newer\n"))
    assert stored_session(data, session).roles_from == object_identity.ROLES_FROM_SESSION
    assert who(session) == ("bob", ["staff"])
    delete_row(data)
    assert who(session) == (None, [])


# ---- remote identity-source users ----------------------------------------

class _FakeVerify:
    """Stands in for the upstream verify endpoint; never touches the network."""

    def __init__(self):
        self.answers = {}
        self.calls = 0
        self.now = 1000.0

    def fetch(self, url, authorization, timeout, max_bytes, extra_headers=None):
        self.calls += 1
        payload = self.answers.get(authorization)
        if payload is None:
            return 401, b"", "application/json"
        audience = (extra_headers or {}).get(object_identity_sources.AUDIENCE_HEADER)
        return 200, json.dumps({"audience": audience, **payload}).encode(), "application/json"

    def clock(self):
        return self.now


@pytest.fixture
def upstream(data, monkeypatch):
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, "https://verify.invalid/api/auth/verify/")
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, "test-shared-secret-0123")
    monkeypatch.setenv(object_identity_sources.IDENTITY_AUDIENCE_ENV, "box-test.example")
    monkeypatch.setenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, "staff")
    monkeypatch.delenv(object_identity_sources.POSITIVE_CACHE_ENV, raising=False)
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
    [source] = object_identity_sources.configured_sources()
    fake = _FakeVerify()
    monkeypatch.setattr(source, "fetch", fake.fetch)
    monkeypatch.setattr(source, "clock", fake.clock)
    fake.source = source
    yield fake
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)


def remote_who(token):
    status, _, payload = request("/identity", headers=[("authorization", f"Token {token}")])
    assert status == 200, payload
    return payload["subject"]["user_id"], payload["subject"]["roles"]


def test_a_remote_user_s_roles_are_the_upstream_answer_bounded_by_the_cache_ttl(data, upstream):
    """No local session, no snapshot of ours: the roles are the upstream's
    latest answer, trusted for DBBASIC_IDENTITY_CACHE_TTL_SECONDS (30 s by
    default). No call per request inside that window."""
    upstream.answers["Token remote-1"] = {"user_id": 7, "roles": ["staff"]}
    assert remote_who("remote-1") == ("7", ["staff"])
    calls = upstream.calls

    upstream.answers["Token remote-1"] = {"user_id": 7, "roles": []}
    upstream.now += upstream.source.positive_ttl - 1
    assert remote_who("remote-1") == ("7", ["staff"])  # inside the TTL: the cached answer
    assert upstream.calls == calls

    upstream.now += 2
    assert remote_who("remote-1") == ("7", [])  # past it: asked again
    assert upstream.calls == calls + 1


def test_a_remote_user_disabled_or_stripped_here_is_refused_on_the_next_request(data, upstream):
    """The local registry still outranks the upstream, inside the cache TTL."""
    upstream.answers["Token remote-7"] = {"user_id": 7, "roles": ["staff"]}
    add_user("7", [])
    assert remote_who("remote-7") == (None, [])  # a local user, not linked: refused
    object_identity.set_user_identity_source("7", upstream.source.name, base_dir=data)
    assert remote_who("remote-7") == ("7", ["staff"])  # local row roles do not cap upstream roles
    object_identity._update_user("7", lambda u: replace(u, status="disabled"), base_dir=data, now=None)
    assert remote_who("remote-7") == (None, [])


# ---- cost: the roles come from the parse the standing check already made ----

def test_resolving_a_session_does_not_re_read_users_tsv_when_unchanged(data, monkeypatch):
    # Aging mtime no longer makes a just-written file cacheable (ctime is judged
    # too), so switch the racy window off: this test is about unchanged files.
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 0)
    add_user("bob", ["staff"])
    session = new_session("bob")
    age_identity_files(data)
    assert object_identity.resolve_session_token(session, base_dir=data).roles == ("staff",)
    parses = []
    real = object_identity._parse_user_standings
    monkeypatch.setattr(object_identity, "_parse_user_standings", lambda path: parses.append(path) or real(path))
    for _ in range(5):
        assert object_identity.resolve_session_token(session, base_dir=data).roles == ("staff",)
    assert parses == []
