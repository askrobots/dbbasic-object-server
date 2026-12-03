"""Changing or removing a password signs out whoever used the old one.

Before: a reset by emailed link revoked the user's sessions, but an admin
setting a password (POST /identity/users/{id}/password, its /admin alias,
`set-password` on the CLI) or removing one (DELETE, `remove-password`)
revoked nothing, so whoever was signed in with the old password stayed
signed in.

Now object_credentials.set_password / remove_password end the user's
sessions themselves, after the credential is written, so every path that
writes a password does it. One exception: a signed-in admin changing their
OWN password over the route keeps the session the request came with. API
keys are never touched (a key is a separate credential). If the password is
written but the sessions cannot be ended, the caller is told so -- a 500
with code password_sessions_not_ended, a CLI exit of 1 -- never "ok".

HTTP tests run with enforcement on and off: revocation is a write to
sessions.tsv and must not depend on enforcement.
"""

import io
import json

import pytest

from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records
from test_object_signup import _post, open_signup  # noqa: F401 -- open_signup is a fixture

import object_credentials
import object_identity
import object_identity_cli
import object_identity_sources
import object_server
import object_setup
import object_signup

OLD = "the-old-password-1"
NEW = "the-new-password-2"

POLICY = {
    "access_mode": "role_based",
    "admin_roles": ["admin"],
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "notes", "reason": "every signed-in user reads notes"},
    ],
}


@pytest.fixture(params=[True, False], ids=["enforced", "unenforced"])
def data(request, tmp_path, monkeypatch):
    data = tmp_path / "data"
    write_records(data, "notes", "id\ttitle\nn1\thello\n")
    save_permission_policy(data, POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true" if request.param else "false")
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    monkeypatch.setattr(object_server, "PASSWORD_LOGIN_FAILURE_DELAY_SECONDS", 0)
    for name in (object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV, object_server.PERMISSION_TRUST_HEADERS_ENV,
                 object_identity_sources.IDENTITY_VERIFY_URL_ENV):
        monkeypatch.delenv(name, raising=False)
    return data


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


def add_user(user_id, roles=(), password=OLD, email=None):
    body = {"user_id": user_id, "roles": list(roles)}
    if email:
        body["email"] = email
    status, payload = call("POST", "/identity/users", body, admin=True)
    assert status == 201, payload
    if password:
        status, payload = call("POST", f"/identity/users/{user_id}/password", {"password": password}, admin=True)
        assert status == 200 and payload["sessions_revoked"] == 0, payload


def login(user_id, password):
    """A password sign-in; the token, or None when refused."""
    status, payload = call("POST", "/identity/session", {"user_id": user_id, "password": password})
    if status == 201:
        return payload["token"]
    assert status == 401, (status, payload)
    return None


def admin_session(user_id):
    status, payload = call("POST", "/identity/sessions", {"user_id": user_id}, admin=True)
    assert status == 201, payload
    return payload["token"]


def new_key(user_id):
    status, payload = call("POST", f"/identity/users/{user_id}/api-keys", {"name": "laptop"}, admin=True)
    assert status == 200, payload
    return payload["token"]


def who(token):
    status, payload = call("GET", "/identity", token=token)
    assert status == 200, payload
    return payload["subject"]["user_id"]


def signed_in_as_bob(data):
    """Two sessions (a password sign-in and an admin-minted one) and a key."""
    add_user("bob", ["staff"])
    sessions = [login("bob", OLD), admin_session("bob")]
    key = new_key("bob")
    assert all(who(token) == "bob" for token in [*sessions, key])
    return sessions, key


def assert_bob_signed_out_but_new_password_works(sessions, key, *, new=NEW):
    for token in sessions:
        assert who(token) is None
    assert who(key) == "bob"                       # keys are not the password
    assert login("bob", OLD) is None
    if new is not None:
        fresh = login("bob", new)
        assert fresh and who(fresh) == "bob"


def live_sessions(data, user_id):
    return [s for s in object_identity.list_sessions(base_dir=data)
            if s["user_id"] == user_id and not s.get("revoked_at")]


# ---- the admin route --------------------------------------------------------

@pytest.mark.parametrize("prefix", ["/identity", "/admin/identity"])
def test_an_admin_setting_a_password_ends_the_users_sessions(data, prefix):
    sessions, key = signed_in_as_bob(data)
    status, payload = call("POST", f"{prefix}/users/bob/password", {"password": NEW}, admin=True)
    assert status == 200, payload
    assert payload["operation"] == "replaced" and payload["sessions_revoked"] == 2
    assert_bob_signed_out_but_new_password_works(sessions, key)


def test_an_admin_removing_a_password_ends_the_users_sessions(data):
    sessions, key = signed_in_as_bob(data)
    status, payload = call("DELETE", "/identity/users/bob/password", admin=True)
    assert status == 200 and payload["removed"] is True
    assert_bob_signed_out_but_new_password_works(sessions, key, new=None)
    assert live_sessions(data, "bob") == []


def test_removing_a_password_that_was_not_there_ends_nothing(data):
    add_user("bob", password=None)
    session = admin_session("bob")
    status, payload = call("DELETE", "/identity/users/bob/password", admin=True)
    assert status == 200 and payload["removed"] is False
    assert who(session) == "bob"


def test_an_admin_session_changing_another_users_password_ends_all_of_theirs(data):
    add_user("ann", ["admin"])
    ann = login("ann", OLD)
    sessions, key = signed_in_as_bob(data)
    status, payload = call("POST", "/identity/users/bob/password", {"password": NEW}, token=ann)
    assert status == 200, payload
    assert payload["sessions_revoked"] == 2
    assert_bob_signed_out_but_new_password_works(sessions, key)
    assert who(ann) == "ann"                       # the admin's own session is not touched


def test_changing_your_own_password_keeps_exactly_the_session_you_used(data):
    add_user("ann", ["admin"])
    here, elsewhere, minted = login("ann", OLD), login("ann", OLD), admin_session("ann")
    key = new_key("ann")
    status, payload = call("POST", "/identity/users/ann/password", {"password": NEW}, token=here)
    assert status == 200, payload
    assert payload["sessions_revoked"] == 2
    assert who(here) == "ann"
    assert who(elsewhere) is None and who(minted) is None
    assert who(key) == "ann"
    assert [s["session_id"] for s in live_sessions(data, "ann")] == [
        object_identity.resolve_session_token(here, base_dir=data).session_id
    ]
    assert login("ann", OLD) is None and who(login("ann", NEW)) == "ann"


def test_removing_your_own_password_keeps_exactly_the_session_you_used(data):
    add_user("ann", ["admin"])
    here, elsewhere = login("ann", OLD), login("ann", OLD)
    status, payload = call("DELETE", "/identity/users/ann/password", token=here)
    assert status == 200 and payload["removed"] is True
    assert who(here) == "ann" and who(elsewhere) is None
    assert len(live_sessions(data, "ann")) == 1


def test_the_admin_token_changing_an_admins_password_keeps_none_of_their_sessions(data):
    """The token is not anyone's session, so there is nothing to keep."""
    add_user("ann", ["admin"])
    sessions = [login("ann", OLD), admin_session("ann")]
    status, payload = call("POST", "/identity/users/ann/password", {"password": NEW}, admin=True)
    assert status == 200 and payload["sessions_revoked"] == 2
    assert all(who(token) is None for token in sessions)


def test_setting_a_first_password_with_no_sessions_is_fine(data):
    add_user("bob", password=None)
    status, payload = call("POST", "/identity/users/bob/password", {"password": NEW}, admin=True)
    assert status == 200 and payload["operation"] == "created" and payload["sessions_revoked"] == 0
    assert who(login("bob", NEW)) == "bob"


def test_other_users_sessions_are_not_touched(data):
    add_user("carol")
    carol = login("carol", OLD)
    signed_in_as_bob(data)
    assert call("POST", "/identity/users/bob/password", {"password": NEW}, admin=True)[0] == 200
    assert who(carol) == "carol"


def test_when_the_sessions_cannot_be_ended_the_route_says_so(data, monkeypatch):
    sessions, key = signed_in_as_bob(data)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(object_identity, "revoke_user_sessions", broken)
    for method, body in (("POST", {"password": NEW}), ("DELETE", None)):
        status, payload = call(method, "/identity/users/bob/password", body, admin=True)
        assert status == 500, payload
        assert payload["status"] == "error"
        assert payload["code"] == "password_sessions_not_ended"
        assert payload["password_changed"] is True
        assert "could not be ended" in payload["error"] and "disk full" in payload["error"]


def test_a_real_unwritable_sessions_file_is_reported_and_a_retry_finishes_it(data):
    sessions, key = signed_in_as_bob(data)
    path = object_identity.sessions_path(data)
    saved = path.read_bytes()
    path.unlink()
    path.mkdir()                                   # reading it now fails for real
    try:
        status, payload = call("POST", "/identity/users/bob/password", {"password": NEW}, admin=True)
        assert status == 500 and payload["code"] == "password_sessions_not_ended"
        assert object_credentials.verify_password("bob", NEW, base_dir=data)
    finally:
        path.rmdir()
        path.write_bytes(saved)
    status, payload = call("POST", "/identity/users/bob/password", {"password": NEW}, admin=True)
    assert status == 200 and payload["sessions_revoked"] == 2
    assert_bob_signed_out_but_new_password_works(sessions, key)


# ---- the CLI ----------------------------------------------------------------

def run_cli(data, *args, stdin=None, monkeypatch=None):
    if stdin is not None:
        monkeypatch.setattr("sys.stdin", io.StringIO(stdin + "\n"))
    return object_identity_cli.main(["--data-dir", str(data), *args])


def test_cli_set_password_ends_the_users_sessions(data, monkeypatch, capsys):
    sessions, key = signed_in_as_bob(data)
    assert run_cli(data, "set-password", "--user-id", "bob", "--password-stdin",
                   stdin=NEW, monkeypatch=monkeypatch) == 0
    assert "2 session(s) signed out" in capsys.readouterr().out
    assert_bob_signed_out_but_new_password_works(sessions, key)


def test_cli_remove_password_ends_the_users_sessions(data, capsys):
    sessions, key = signed_in_as_bob(data)
    assert run_cli(data, "remove-password", "--user-id", "bob") == 0
    assert "signed out" in capsys.readouterr().out
    assert_bob_signed_out_but_new_password_works(sessions, key, new=None)


def test_cli_reports_sessions_it_could_not_end(data, monkeypatch, capsys):
    signed_in_as_bob(data)
    monkeypatch.setattr(object_identity, "revoke_user_sessions",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    assert run_cli(data, "set-password", "--user-id", "bob", "--password-stdin",
                   stdin=NEW, monkeypatch=monkeypatch) == 1
    assert "could not be ended" in capsys.readouterr().err


def test_cli_create_superuser_sets_a_first_password(data, monkeypatch):
    assert run_cli(data, "create-superuser", "--user-id", "root", "--password-stdin",
                   stdin=NEW, monkeypatch=monkeypatch) == 0
    assert who(login("root", NEW)) == "root"


# ---- reset link, signup, setup ---------------------------------------------

def test_a_reset_link_still_ends_every_session(data):
    add_user("bob", ["staff"], email="bob@example.org")
    sessions, key = [login("bob", OLD), admin_session("bob")], new_key("bob")
    link = object_signup.issue_token(object_signup.PASSWORD_RESET, "bob", "bob@example.org", base_dir=data)
    assert object_signup.reset_password(link, NEW, base_dir=data) is not None
    assert_bob_signed_out_but_new_password_works(sessions, key)


@pytest.mark.parametrize("enforce", [True, False], ids=["enforced", "unenforced"])
def test_a_reset_link_whose_sessions_cannot_be_ended_says_so(open_signup, monkeypatch, enforce):  # noqa: F811
    data_dir = open_signup
    monkeypatch.setattr(object_server, "_permission_enforcement_enabled", lambda: enforce)
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], OLD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=data_dir)
    monkeypatch.setattr(object_identity, "revoke_user_sessions",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    status, headers, body = _post("/reset/confirm", {"token": token, "password": NEW})
    assert status == 500
    assert b"couldn't sign you out of your other sessions" in body
    assert b"location" not in headers


def test_signup_confirmation_sets_a_first_password(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)
    confirmed = object_signup.confirm_signup(token, NEW, "Ann", base_dir=tmp_path)
    assert confirmed["status"] == "active"
    assert object_credentials.verify_password(user["user_id"], NEW, base_dir=tmp_path)


def test_first_time_setup_sets_a_first_password(tmp_path):
    code = object_setup.new_code()
    object_setup.code_path(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    object_setup.code_path(tmp_path).write_text(object_setup.code_hash(object_setup.normalize_code(code)) + "\n")
    assert object_setup.waiting(tmp_path)
    user = object_setup.complete(code, "root@example.org", NEW, "Root", base_dir=tmp_path)
    assert user is not None
    assert object_credentials.verify_password(user["user_id"], NEW, base_dir=tmp_path)


# ---- the library function itself -------------------------------------------

def test_set_password_keeps_only_the_named_session_of_that_user(tmp_path):
    object_credentials.set_password("u1", OLD, base_dir=tmp_path)
    keep = object_identity.create_session({"user_id": "u1"}, base_dir=tmp_path)
    drop = object_identity.create_session({"user_id": "u1"}, base_dir=tmp_path)
    other = object_identity.create_session({"user_id": "u2"}, base_dir=tmp_path)
    result = object_credentials.set_password(
        "u1", NEW, base_dir=tmp_path, keep_session_id=keep["session"]["session_id"])
    assert result["sessions_revoked"] == 1
    assert object_identity.resolve_session_token(keep["token"], base_dir=tmp_path) is not None
    assert object_identity.resolve_session_token(drop["token"], base_dir=tmp_path) is None
    assert object_identity.resolve_session_token(other["token"], base_dir=tmp_path) is not None

    # keeping another user's session id does not spare anything of u1's
    again = object_identity.create_session({"user_id": "u1"}, base_dir=tmp_path)
    object_credentials.set_password("u1", OLD, base_dir=tmp_path, keep_session_id=other["session"]["session_id"])
    assert object_identity.resolve_session_token(again["token"], base_dir=tmp_path) is None
    assert object_identity.resolve_session_token(keep["token"], base_dir=tmp_path) is None


def test_a_failed_revocation_is_not_an_oserror_or_valueerror(tmp_path, monkeypatch):
    """Callers read OSError/ValueError as "nothing changed"; here the password did."""
    monkeypatch.setattr(object_identity, "revoke_user_sessions",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(object_credentials.SessionRevocationError) as caught:
        object_credentials.set_password("u1", NEW, base_dir=tmp_path)
    assert not isinstance(caught.value, (OSError, ValueError))
    assert object_credentials.verify_password("u1", NEW, base_dir=tmp_path)


def test_changing_your_own_password_from_the_browser_keeps_the_cookie_session(data):
    """The same exception when the session comes in the cookie, as from a page."""
    add_user("ann", ["admin"])
    here, elsewhere = login("ann", OLD), login("ann", OLD)
    status, _, payload = request(
        "/identity/users/ann/password",
        method="POST",
        body=json.dumps({"password": NEW}).encode(),
        headers=[("cookie", f"{object_server.SESSION_COOKIE_NAME}={here}"),
                 ("content-type", "application/json")],
    )
    assert status == 200, payload
    assert payload["sessions_revoked"] == 1
    assert who(here) == "ann" and who(elsewhere) is None
