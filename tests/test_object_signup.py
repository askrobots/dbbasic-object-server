"""Self-service signup, email verification and password reset (object_signup + the browser routes)."""

import os
import re
import stat
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_credentials
import object_identity
import object_packages
import object_permission_store
import object_permissions
import object_records
import object_server
import object_signup

from test_object_server import raw_request

PACKAGES_ROOT = Path(__file__).resolve().parents[1] / "packages"
NOW = datetime(2026, 9, 28, 12, 0, tzinfo=timezone.utc)
PASSWORD = "correct horse battery"


# ---- tokens ---------------------------------------------------------------


def test_token_is_single_use_and_stored_only_as_a_hash(tmp_path):
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, "u1", "a@example.org", base_dir=tmp_path, now=NOW)

    stored = object_signup.tokens_path(tmp_path).read_text()
    assert token not in stored
    assert object_identity.hash_token(token) in stored
    assert stat.S_IMODE(os.stat(object_signup.tokens_path(tmp_path)).st_mode) == 0o600

    assert object_signup.peek_token(token, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW) is not None
    row = object_signup.consume_token(token, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW)
    assert row["user_id"] == "u1"
    assert object_signup.consume_token(token, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW) is None
    # the used row is gone, not kept around
    assert object_identity.hash_token(token) not in object_signup.tokens_path(tmp_path).read_text()


def test_token_expires_and_only_works_for_its_purpose(tmp_path):
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, "u1", "a@example.org", base_dir=tmp_path, now=NOW)

    assert object_signup.consume_token(token, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW) is None
    later = NOW + object_signup.TOKEN_TTL[object_signup.PASSWORD_RESET] + timedelta(seconds=1)
    assert object_signup.consume_token(token, object_signup.PASSWORD_RESET, base_dir=tmp_path, now=later) is None
    assert object_signup.consume_token("", object_signup.PASSWORD_RESET, base_dir=tmp_path, now=NOW) is None
    assert object_signup.consume_token("nope", object_signup.PASSWORD_RESET, base_dir=tmp_path, now=NOW) is None


def test_a_new_link_retires_the_previous_one_and_the_file_stays_small(tmp_path):
    first = object_signup.issue_token(object_signup.VERIFY_EMAIL, "u1", "a@example.org", base_dir=tmp_path, now=NOW)
    second = object_signup.issue_token(object_signup.VERIFY_EMAIL, "u1", "a@example.org", base_dir=tmp_path, now=NOW)
    object_signup.issue_token(object_signup.PASSWORD_RESET, "u1", "a@example.org", base_dir=tmp_path, now=NOW)

    assert object_signup.peek_token(first, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW) is None
    assert object_signup.peek_token(second, object_signup.VERIFY_EMAIL, base_dir=tmp_path, now=NOW) is not None

    # a write long after everything expired keeps only the new row
    much_later = NOW + timedelta(days=30)
    object_signup.issue_token(object_signup.VERIFY_EMAIL, "u2", "b@example.org", base_dir=tmp_path, now=much_later)
    rows = object_signup._read_tokens(object_signup.tokens_path(tmp_path))
    assert [r["user_id"] for r in rows] == ["u2"]


# ---- accounts ---------------------------------------------------------------


def test_register_creates_a_pending_user_in_its_own_account(tmp_path):
    result = object_signup.register("Ann@Example.org", base_dir=tmp_path, now=NOW)

    assert result["outcome"] == "created"
    user = result["user"]
    assert user["status"] == object_identity.PENDING_STATUS
    assert user["roles"] == []
    assert user["display_name"] == ""
    assert object_identity.get_account(user["account_id"], base_dir=tmp_path)["status"] == "active"
    # no password exists until the person who holds the mailbox chooses one
    assert not object_credentials.has_password(user["user_id"], base_dir=tmp_path)
    # pending means no session, through the same gate every login uses
    with pytest.raises(ValueError):
        object_identity.create_session({"user_id": user["user_id"]}, base_dir=tmp_path, require_known_user=True)


def test_register_again_does_not_create_a_second_user(tmp_path):
    first = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)
    again = object_signup.register("ANN@example.org", base_dir=tmp_path, now=NOW)
    assert again["outcome"] == "pending"
    assert again["user"]["user_id"] == first["user"]["user_id"]

    object_identity.set_user_status(first["user"]["user_id"], "active", base_dir=tmp_path)
    exists = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)
    assert exists["outcome"] == "exists"
    assert len(object_identity.list_users(base_dir=tmp_path)) == 1
    assert not object_credentials.has_password(first["user"]["user_id"], base_dir=tmp_path)


@pytest.mark.parametrize("email", ["not-an-email", "a@b", "a b@example.org"])
def test_register_refuses_bad_input_before_creating_anything(tmp_path, email):
    with pytest.raises(object_signup.SignupError):
        object_signup.register(email, base_dir=tmp_path)
    assert object_identity.list_users(base_dir=tmp_path) == []
    assert object_identity.list_accounts(base_dir=tmp_path) == []


def test_confirming_sets_the_chosen_password_and_activates_once(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)

    with pytest.raises(object_signup.SignupError):
        object_signup.confirm_signup(token, "short", base_dir=tmp_path)
    # a password that won't do leaves the link usable, and the user pending with no password
    assert object_signup.peek_token(token, object_signup.VERIFY_EMAIL, base_dir=tmp_path) is not None
    assert not object_credentials.has_password(user["user_id"], base_dir=tmp_path)

    confirmed = object_signup.confirm_signup(token, PASSWORD, base_dir=tmp_path)
    assert confirmed["status"] == "active"
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    assert object_signup.confirm_signup(token, "a second password", base_dir=tmp_path) is None
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)


def test_a_stranger_who_signs_up_with_my_address_gets_no_way_in(tmp_path):
    """The pre-hijack: signing up first with someone's address must not choose their password."""
    stranger = object_signup.register("victim@example.org", base_dir=tmp_path, now=NOW)["user"]
    # nothing the stranger typed can be used to sign in as that address
    assert not object_credentials.has_password(stranger["user_id"], base_dir=tmp_path)
    with pytest.raises(ValueError):
        object_identity.create_session({"user_id": stranger["user_id"]}, base_dir=tmp_path, require_known_user=True)

    # the real owner signs up too, gets the link, and chooses the password
    owner = object_signup.register("Victim@Example.org", base_dir=tmp_path, now=NOW)
    assert owner["outcome"] == "pending" and owner["user"]["user_id"] == stranger["user_id"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, stranger["user_id"], "victim@example.org", base_dir=tmp_path)
    confirmed = object_signup.confirm_signup(token, "the owner's own password", "  Victim Owner ", base_dir=tmp_path)
    assert object_credentials.verify_password(stranger["user_id"], "the owner's own password", base_dir=tmp_path)
    # the name is the mailbox holder's too, not whatever the first signup typed
    assert confirmed["display_name"] == "Victim Owner"


def test_a_pending_user_made_before_the_fix_keeps_no_stranger_password(tmp_path):
    """Old data: a pending user whose password a stranger chose at signup."""
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    object_credentials.set_password(user["user_id"], "the stranger's password", base_dir=tmp_path)
    # pending users cannot sign in, password or no password
    with pytest.raises(ValueError):
        object_identity.create_session({"user_id": user["user_id"]}, base_dir=tmp_path, require_known_user=True)

    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)
    object_signup.confirm_signup(token, PASSWORD, base_dir=tmp_path)
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    assert not object_credentials.verify_password(user["user_id"], "the stranger's password", base_dir=tmp_path)


def test_a_confirm_link_never_changes_an_account_already_in_use(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    object_identity.set_user_status(user["user_id"], "active", base_dir=tmp_path)

    assert object_signup.confirm_signup(token, "an attacker's password", base_dir=tmp_path) is None
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)


def test_verify_never_reactivates_a_disabled_user(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)
    object_identity.set_user_status(user["user_id"], "disabled", base_dir=tmp_path)

    assert object_signup.confirm_signup(token, PASSWORD, base_dir=tmp_path) is None
    assert object_identity.get_user(user["user_id"], base_dir=tmp_path)["status"] == "disabled"


def test_a_link_sent_to_an_old_address_proves_nothing(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], "someone-else@example.org", base_dir=tmp_path)

    assert object_signup.confirm_signup(token, PASSWORD, base_dir=tmp_path) is None
    assert object_identity.get_user(user["user_id"], base_dir=tmp_path)["status"] == "pending"
    assert not object_credentials.has_password(user["user_id"], base_dir=tmp_path)


def test_reset_sets_the_password_and_signs_out_everywhere(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    object_identity.set_user_status(user["user_id"], "active", base_dir=tmp_path)
    session = object_identity.create_session({"user_id": user["user_id"]}, base_dir=tmp_path, require_known_user=True)
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=tmp_path)

    with pytest.raises(object_signup.SignupError):
        object_signup.reset_password(token, "short", base_dir=tmp_path)
    # a password that won't do leaves the link usable
    assert object_signup.peek_token(token, object_signup.PASSWORD_RESET, base_dir=tmp_path) is not None

    assert object_signup.reset_password(token, "a brand new password", base_dir=tmp_path)["user_id"] == user["user_id"]
    assert object_credentials.verify_password(user["user_id"], "a brand new password", base_dir=tmp_path)
    assert not object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    assert object_identity.resolve_session_token(session["token"], base_dir=tmp_path) is None
    assert object_signup.reset_password(token, "yet another password", base_dir=tmp_path) is None


def test_reset_confirms_a_pending_address(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=tmp_path)

    assert object_signup.reset_password(token, "a brand new password", base_dir=tmp_path)["status"] == "active"


def _active_user_with_password(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=tmp_path)
    object_identity.set_user_status(user["user_id"], "active", base_dir=tmp_path)
    return user


@pytest.mark.parametrize("change", ["set", "removed"])
def test_a_reset_link_does_not_survive_a_later_password_change(tmp_path, change):
    """An admin resets or removes the password after the link went out (say, because the account was
    compromised): before, the link still chose a new password for the rest of its hour."""
    user = _active_user_with_password(tmp_path)
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=tmp_path)
    if change == "set":
        object_credentials.set_password(user["user_id"], "the admin's new password", base_dir=tmp_path)
    else:
        object_credentials.remove_password(user["user_id"], base_dir=tmp_path)

    assert object_signup.peek_token(token, object_signup.PASSWORD_RESET, base_dir=tmp_path) is None
    assert object_signup.reset_password(token, "an attacker's password", base_dir=tmp_path) is None
    assert not object_credentials.verify_password(user["user_id"], "an attacker's password", base_dir=tmp_path)


def test_a_confirm_link_does_not_survive_a_password_set_after_it(tmp_path):
    """A pending user whose password an operator set after the link went out: the link must not replace it."""
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    token = object_signup.issue_token(object_signup.VERIFY_EMAIL, user["user_id"], user["email"], base_dir=tmp_path)
    object_credentials.set_password(user["user_id"], "the operator's password", base_dir=tmp_path)

    assert object_signup.confirm_signup(token, "someone else's password", base_dir=tmp_path) is None
    assert object_credentials.verify_password(user["user_id"], "the operator's password", base_dir=tmp_path)


def test_a_link_from_before_links_were_bound_to_the_password_is_refused(tmp_path):
    """A row written without the credential column (an older server) fails closed."""
    user = _active_user_with_password(tmp_path)
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=tmp_path)
    path = object_signup.tokens_path(tmp_path)
    rows = object_signup._read_tokens(path)
    for row in rows:
        row.pop("credential", None)
    object_signup._write_tokens(path, rows)

    assert object_signup.reset_password(token, "a brand new password", base_dir=tmp_path) is None
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)


@pytest.mark.parametrize("status", ["disabled", "suspended", ""])
def test_a_reset_link_does_nothing_for_a_user_who_is_no_longer_active_or_pending(tmp_path, status):
    """Only "disabled" used to be refused: a status this version does not know (a hand edit, a newer
    version's "suspended", an emptied cell) let the link set the password. Unknown is not active."""
    import csv
    user = _active_user_with_password(tmp_path)
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=tmp_path)
    path = object_identity.users_path(tmp_path)
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        fields, rows = reader.fieldnames, list(reader)
    for row in rows:
        row["status"] = status
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter="\t")
        writer.writeheader()
        writer.writerows(rows)

    assert object_signup.reset_password(token, "a brand new password", base_dir=tmp_path) is None
    assert object_credentials.verify_password(user["user_id"], PASSWORD, base_dir=tmp_path)


def test_disabled_users_get_no_reset_link(tmp_path):
    user = object_signup.register("ann@example.org", base_dir=tmp_path, now=NOW)["user"]
    assert object_signup.reset_candidate("ANN@example.org", base_dir=tmp_path)["user_id"] == user["user_id"]
    object_identity.set_user_status(user["user_id"], "disabled", base_dir=tmp_path)
    assert object_signup.reset_candidate("ann@example.org", base_dir=tmp_path) is None
    assert object_signup.reset_candidate("nobody@example.org", base_dir=tmp_path) is None


# ---- whether it may run ---------------------------------------------------


@pytest.mark.parametrize("value,expected", [
    ("https://example.org", "https://example.org"),
    ("https://example.org/", "https://example.org"),
    ("https://example.org/app", "https://example.org/app"),
    ("http://localhost:8001", "http://localhost:8001"),
    ("http://example.org", None),
    ("example.org", None),
    ("https://example.org/?next=x", None),
    ("", None),
])
def test_public_url_must_be_https_except_on_this_machine(value, expected):
    assert object_signup.public_url({object_signup.PUBLIC_URL_ENV: value}) == expected


def test_the_starter_policy_no_longer_blocks_open_signup_but_the_rule_it_used_to_carry_does():
    starter = object_permissions.policy_from_dict(object_permission_store.starter_policy_payload())
    assert object_signup.unscoped_registered_rules(starter) == []

    # The rule the starter policy used to ship, still present on a box that
    # started from it and that nobody removed.
    legacy = object_permissions.policy_from_dict({
        "access_mode": "role_based",
        "rules": [{"effect": "allow", "principal": "registered", "actions": ["read", "execute"],
                   "reason": "signed-in users can read and run objects"}],
    })
    assert object_signup.unscoped_registered_rules(legacy)

    scoped = object_permissions.PermissionPolicy(rules=(
        object_permissions.PermissionRule.allow("registered", ["read", "create"], collection="notes", row_filter={"owner_id": "$user_id"}),
        object_permissions.PermissionRule.allow("public", ["read"]),
    ))
    assert object_signup.unscoped_registered_rules(scoped) == []


def test_blockers_name_everything_that_is_missing(tmp_path):
    blockers = object_signup.signup_blockers(
        policy=object_permissions.PermissionPolicy(),
        enforcement_enabled=False,
        password_login_enabled=False,
        base_dir=tmp_path,
        env={},
    )
    text = "\n".join(blockers)
    for needed in ("DBBASIC_ENABLE_SIGNUP", "DBBASIC_ENABLE_PASSWORD_LOGIN", "DBBASIC_ENABLE_PERMISSION_ENFORCEMENT",
                   "DBBASIC_SMTP_MODE", "app-email", "DBBASIC_PUBLIC_URL"):
        assert needed in text

    reset = "\n".join(object_signup.reset_blockers(password_login_enabled=True, base_dir=tmp_path, env={}))
    assert "DBBASIC_ENABLE_PASSWORD_RESET" in reset and "DBBASIC_ENABLE_PERMISSION_ENFORCEMENT" not in reset


# ---- the browser flow -------------------------------------------------------


@pytest.fixture
def open_signup(tmp_path, monkeypatch):
    """A server where signup and reset may run: email in log mode, app-email installed."""
    data_dir = tmp_path / "data"
    object_root = tmp_path / "objects"
    object_root.mkdir()
    object_packages.install_package("app-email", root=PACKAGES_ROOT, base_dir=data_dir,
                                    object_roots=[object_root], allow_replace=True)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    monkeypatch.setenv(object_signup.SIGNUP_ENV, "true")
    monkeypatch.setenv(object_signup.PASSWORD_RESET_ENV, "true")
    monkeypatch.setenv(object_signup.PUBLIC_URL_ENV, "https://desk.example.org")
    monkeypatch.setenv("DBBASIC_SMTP_MODE", "log")
    monkeypatch.setenv(object_server.COOKIE_SECURE_ENV, "false")
    monkeypatch.setattr(object_server, "_permission_enforcement_enabled", lambda: True)
    monkeypatch.setattr(object_server, "PASSWORD_LOGIN_FAILURE_DELAY_SECONDS", 0)
    assert object_server._signup_blockers() == []
    return data_dir


def _post(path, form, headers=()):
    return raw_request(
        path,
        method="POST",
        body=urllib.parse.urlencode(form).encode(),
        headers=[("content-type", "application/x-www-form-urlencoded"), *headers],
    )


def _mail(data_dir):
    return object_records.read_collection_records("email_outbox", base_dir=data_dir)


def _token_from(mail_row, path):
    match = re.search(r"https://desk\.example\.org" + re.escape(path) + r"\?token=([A-Za-z0-9_%-]+)", mail_row["text_body"])
    assert match, mail_row["text_body"]
    return urllib.parse.unquote(match.group(1))


def _cookie(headers):
    value = headers.get(b"set-cookie", b"").decode()
    return value.split(";", 1)[0]


def test_signup_is_closed_until_everything_is_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(tmp_path))
    monkeypatch.setenv(object_signup.SIGNUP_ENV, "true")

    status, _, body = raw_request("/signup")
    assert status == 403
    assert b"can't be created" in body
    status, _, _ = _post("/signup", {"email": "ann@example.org"})
    assert status == 403
    assert object_identity.list_users(base_dir=tmp_path) == []

    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    _, _, login = raw_request("/login")
    assert b"Create an account" not in login and b"Forgot your password" not in login


def test_signup_verify_and_sign_in(open_signup, monkeypatch):
    data_dir = open_signup
    _, _, login = raw_request("/login")
    assert b'href="/signup"' in login and b'href="/reset"' in login
    assert b"choose your password there" in login

    # the form asks for no password
    _, _, form = raw_request("/signup")
    assert b'name="password"' not in form

    # a password sent anyway (an old form, a script) is ignored
    status, headers, _ = _post("/signup", {"email": "ann@example.org", "display_name": "Not Ann", "password": "sent by a stranger"})
    assert status == 303 and headers[b"location"] == b"/signup?sent=1"
    (pending,) = object_identity.find_users_by_email("ann@example.org", base_dir=data_dir)
    assert not object_credentials.has_password(pending["user_id"], base_dir=data_dir)
    assert pending["display_name"] == ""
    status, _, body = raw_request("/signup", query_string="sent=1")
    assert b"Check your email" in body

    (mail,) = _mail(data_dir)
    assert mail["to"] == "ann@example.org"
    assert "choose your password" in mail["text_body"]
    token = _token_from(mail, "/verify")
    (user,) = object_identity.find_users_by_email("ann@example.org", base_dir=data_dir)
    assert user["status"] == "pending"

    # a password typed into the signup form, or at sign-in, gets a stranger nothing
    for guess in (PASSWORD, "sent by a stranger"):
        status, headers, _ = _post("/login", {"email": "ann@example.org", "password": guess})
        assert headers[b"location"] == b"/login?error=1"
    assert b"set-cookie" not in headers
    assert len(_mail(data_dir)) == 1

    # opening the link only shows the form, and does not use the link up
    status, _, body = raw_request("/verify", query_string=f"token={token}")
    assert status == 200 and b"Confirm my email" in body and b'name="password"' in body
    assert object_signup.peek_token(token, object_signup.VERIFY_EMAIL, base_dir=data_dir) is not None

    # a password that won't do keeps the link alive
    status, _, body = _post("/verify", {"token": token, "password": "short", "display_name": "Ann <b>"})
    assert status == 400 and b"at least 8 characters" in body and b"Ann &lt;b&gt;" in body
    assert object_signup.peek_token(token, object_signup.VERIFY_EMAIL, base_dir=data_dir) is not None

    monkeypatch.setenv(object_server.LANDING_PATH_ENV, "/sell/?confirmed=1")
    status, headers, _ = _post("/verify", {"token": token, "password": PASSWORD, "display_name": "Ann"})
    assert status == 303 and headers[b"location"] == b"/sell/?confirmed=1"
    assert _cookie(headers).startswith("dbbasic_session=") and _cookie(headers) != "dbbasic_session="
    (user,) = object_identity.find_users_by_email("ann@example.org", base_dir=data_dir)
    assert user["status"] == "active" and user["display_name"] == "Ann"

    status, _, body = raw_request("/verify", query_string=f"token={token}")
    assert status == 400 and b"expired or was already used" in body and b'href="/signup"' in body
    status, _, body = _post("/verify", {"token": token, "password": "another password"})
    assert status == 400 and b"expired or was already used" in body

    status, headers, _ = _post("/login", {"email": "ann@example.org", "password": PASSWORD})
    assert headers[b"location"] == b"/sell/?confirmed=1" and _cookie(headers).startswith("dbbasic_session=")


def test_a_landing_path_that_is_not_local_is_reported_not_silently_ignored(open_signup, monkeypatch):
    assert object_server._signup_blockers() == []
    monkeypatch.setenv(object_server.LANDING_PATH_ENV, "https://evil.example/")
    (blocker,) = object_server._signup_blockers()
    assert "DBBASIC_AUTH_LANDING_PATH" in blocker
    monkeypatch.setenv(object_server.LANDING_PATH_ENV, "/sell/?confirmed=1")
    assert object_server._signup_blockers() == []


def test_the_landing_path_is_local_only(monkeypatch):
    monkeypatch.delenv(object_server.LANDING_PATH_ENV, raising=False)
    assert object_server._landing_path() == "/"
    for bad in ("https://evil.example/", "//evil.example", "evil", "/a\\b"):
        monkeypatch.setenv(object_server.LANDING_PATH_ENV, bad)
        assert object_server._landing_path() == "/"
    monkeypatch.setenv(object_server.LANDING_PATH_ENV, "/sell/")
    assert object_server._landing_path() == "/sell/"


def test_auth_pages_send_an_origin_with_their_forms(open_signup):
    """no-referrer made browsers send "Origin: null" with a form post, which the same-origin check refuses."""
    for path in ("/login", "/signup", "/reset"):
        _, _, body = raw_request(path)
        assert b'<meta name="referrer" content="strict-origin">' in body
        assert b"no-referrer" not in body


def test_signup_for_a_taken_address_looks_the_same_but_tells_the_mailbox(open_signup):
    data_dir = open_signup
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)

    status, headers, _ = _post("/signup", {"email": "Ann@Example.org"})
    assert status == 303 and headers[b"location"] == b"/signup?sent=1"
    (mail,) = _mail(data_dir)
    assert mail["subject"] == "You already have an account"
    assert "https://desk.example.org/reset" in mail["text_body"]
    assert len(object_identity.list_users(base_dir=data_dir)) == 1


def test_signup_form_errors_keep_what_was_typed(open_signup):
    status, _, body = _post("/signup", {"email": "not an email"})
    assert status == 400
    assert b"valid email" in body
    assert b'value="not an email"' in body


def test_signup_is_rate_limited_per_address_and_per_ip(open_signup, monkeypatch):
    monkeypatch.setattr(object_server, "SIGNUP_ATTEMPTS_PER_HOUR_PER_IP", 2)
    _post("/signup", {"email": "a1@example.org"})
    _post("/signup", {"email": "a2@example.org"})
    status, _, body = _post("/signup", {"email": "a3@example.org"})
    assert status == 429 and b"Too many" in body
    assert len(object_identity.list_users(base_dir=open_signup)) == 2


def test_a_cross_site_signup_form_is_refused(open_signup):
    status, _, _ = _post("/signup", {"email": "ann@example.org"},
                         headers=[("host", "desk.example.org"), ("origin", "https://evil.example")])
    assert status == 400
    assert object_identity.list_users(base_dir=open_signup) == []


def test_password_reset_end_to_end(open_signup):
    data_dir = open_signup
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)
    session = object_identity.create_session({"user_id": user["user_id"]}, base_dir=data_dir, require_known_user=True)

    # an unknown address gets the same answer and no email
    status, headers, _ = _post("/reset", {"email": "nobody@example.org"})
    assert headers[b"location"] == b"/reset?sent=1"
    assert _mail(data_dir) == []

    status, headers, _ = _post("/reset", {"email": "ANN@example.org"})
    assert headers[b"location"] == b"/reset?sent=1"
    (mail,) = _mail(data_dir)
    token = _token_from(mail, "/reset/confirm")

    status, _, body = raw_request("/reset/confirm", query_string=f"token={token}")
    assert status == 200 and b"Choose a new password" in body

    status, _, body = _post("/reset/confirm", {"token": token, "password": "short"})
    assert status == 400 and b"at least 8 characters" in body

    status, headers, _ = _post("/reset/confirm", {"token": token, "password": "a brand new password"})
    assert status == 303 and headers[b"location"] == b"/login?reset=1"
    assert object_identity.resolve_session_token(session["token"], base_dir=data_dir) is None

    _, _, body = raw_request("/login", query_string="reset=1")
    assert b"Your password was changed" in body
    status, headers, _ = _post("/login", {"email": "ann@example.org", "password": "a brand new password"})
    assert headers[b"location"] == b"/"

    status, _, body = _post("/reset/confirm", {"token": token, "password": "another new password"})
    assert status == 400 and b"expired or was already used" in body


def _count_reset_work(monkeypatch):
    """Wrap the steps a reset request spends its time on, and count the calls to each."""
    import secrets as secrets_module

    counts = {}

    def counted(owner, name):
        original = getattr(owner, name)

        def wrapper(*args, **kwargs):
            counts[name] = counts.get(name, 0) + 1
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, wrapper)

    counted(secrets_module, "token_urlsafe")
    counted(object_identity, "hash_token")
    counted(object_signup, "_credential_state")
    counted(object_signup, "_read_tokens")
    counted(object_signup, "_write_tokens")
    counted(object_signup, "reset_email")
    counted(object_server, "_email_address_rate_limited")
    counted(object_identity, "find_users_by_email")
    return counts


def test_a_reset_request_does_the_same_work_for_an_address_without_an_account(open_signup, monkeypatch):
    """An unknown address used to answer after a user lookup and nothing else; a known one also made, hashed and
    stored a token and queued an email. The difference could be timed to learn which addresses have accounts."""
    data_dir = open_signup
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)
    gone = object_signup.register("gone@example.org", base_dir=data_dir)["user"]
    object_identity.set_user_status(gone["user_id"], "disabled", base_dir=data_dir)

    answers, work = {}, {}
    for address in ("ann@example.org", "nobody@example.org", "gone@example.org"):
        with pytest.MonkeyPatch.context() as counting:
            counts = _count_reset_work(counting)
            status, headers, body = _post("/reset", {"email": address})
        answers[address] = (status, headers.get(b"location"), headers.get(b"content-type"), body)
        work[address] = dict(counts)

    assert answers["ann@example.org"] == answers["nobody@example.org"] == answers["gone@example.org"]
    assert work["ann@example.org"] == work["nobody@example.org"] == work["gone@example.org"]
    assert work["ann@example.org"]["token_urlsafe"] >= 1 and work["ann@example.org"]["_write_tokens"] == 1

    # only the address with an account was sent a link, and only its link was stored
    (mail,) = _mail(data_dir)
    assert mail["to"] == "ann@example.org"
    rows = object_signup._read_tokens(object_signup.tokens_path(data_dir))
    assert [r["user_id"] for r in rows] == [user["user_id"]]


def test_a_reset_email_that_cannot_be_queued_does_not_change_the_answer(open_signup, monkeypatch):
    data_dir = open_signup
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)
    unknown = _post("/reset", {"email": "nobody@example.org"})

    def broken_outbox(*args, **kwargs):
        raise OSError("outbox is not writable")

    monkeypatch.setattr(object_signup, "send", broken_outbox)
    known = _post("/reset", {"email": "ann@example.org"})
    assert (known[0], known[1][b"location"], known[2]) == (unknown[0], unknown[1][b"location"], unknown[2])
    events = object_server.object_ops_log.read_events(base_dir=data_dir, kind="auth")
    assert any(e.get("event") == "password_reset_mail_failed" and e.get("user_id") == user["user_id"] for e in events)


def test_a_reset_clears_the_login_lockout(open_signup, monkeypatch):
    data_dir = open_signup
    monkeypatch.setenv(object_server.LOGIN_LOCKOUT_ATTEMPTS_ENV, "2")
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)
    for _ in range(2):
        _post("/login", {"email": "ann@example.org", "password": "wrong password"})
    _, headers, _ = _post("/login", {"email": "ann@example.org", "password": PASSWORD})
    assert headers[b"location"] == b"/login?error=locked"

    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=data_dir)
    _post("/reset/confirm", {"token": token, "password": "a brand new password"})
    _, headers, _ = _post("/login", {"email": "ann@example.org", "password": "a brand new password"})
    assert headers[b"location"] == b"/"


def _json_login(email, password):
    import json
    status, _, _ = raw_request("/identity/session", method="POST",
                               body=json.dumps({"email": email, "password": password}).encode(),
                               headers=[("content-type", "application/json")])
    return status


def test_the_login_lockout_counts_every_spelling_of_one_address(open_signup, monkeypatch):
    """Sign-in matches the address ignoring case and surrounding spaces, but the lockout counted failures per
    spelling, so changing one letter's case (or adding a space, endlessly, over JSON) bought fresh tries."""
    data_dir = open_signup
    monkeypatch.setenv(object_server.LOGIN_LOCKOUT_ATTEMPTS_ENV, "3")
    user = object_signup.register("Ann@Example.org", base_dir=data_dir)["user"]
    object_credentials.set_password(user["user_id"], PASSWORD, base_dir=data_dir)
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)

    _post("/login", {"email": "ann@example.org", "password": "wrong password"})
    _post("/login", {"email": "ANN@example.org", "password": "wrong password"})
    assert _json_login(" ann@example.org ", "wrong password") == 401

    _, headers, _ = _post("/login", {"email": "aNn@example.org", "password": PASSWORD})
    assert headers[b"location"] == b"/login?error=locked"
    assert _json_login("ann@EXAMPLE.org  ", PASSWORD) == 429
    assert _json_login("someone-else@example.org", PASSWORD) == 401      # still per address

    # and a reset, logged under the address as stored ("Ann@Example.org"), ends the run of failures for all of them
    token = object_signup.issue_token(object_signup.PASSWORD_RESET, user["user_id"], user["email"], base_dir=data_dir)
    _post("/reset/confirm", {"token": token, "password": "a brand new password"})
    _, headers, _ = _post("/login", {"email": "ann@example.org", "password": "a brand new password"})
    assert headers[b"location"] == b"/"


def test_admin_capabilities_show_why_signup_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(tmp_path))
    identity = object_server._admin_capabilities_payload()["identity"]
    assert identity["signup_enabled"] is False
    assert any("DBBASIC_ENABLE_SIGNUP" in b for b in identity["signup_blockers"])
    assert identity["public_url_env"] == "DBBASIC_PUBLIC_URL"


# ---- lookalike addresses ------------------------------------------------------

FULLWIDTH_ANN = "\uff41nn@example.org"        # "\uff41nn": looks like ann@example.org, NFKC folds it to that


def _active(data_dir, user_id, email, password=PASSWORD):
    object_identity.create_user({"user_id": user_id, "email": email}, base_dir=data_dir)
    object_credentials.set_password(user_id, password, base_dir=data_dir)


def test_a_lookalike_address_is_the_same_address_at_signup(open_signup):
    data_dir = open_signup
    user = object_signup.register("ann@example.org", base_dir=data_dir)["user"]
    object_identity.set_user_status(user["user_id"], "active", base_dir=data_dir)

    for lookalike in (FULLWIDTH_ANN, "ANN@EXAMPLE.ORG", "ann@ex\uff41mple.org"):
        result = object_signup.register(lookalike, base_dir=data_dir)
        assert result["outcome"] == "exists" and result["user"]["user_id"] == user["user_id"]
    assert len(object_identity.list_users(base_dir=data_dir)) == 1

    status, headers, _ = _post("/signup", {"email": FULLWIDTH_ANN})
    assert headers[b"location"] == b"/signup?sent=1"
    (mail,) = _mail(data_dir)
    assert mail["subject"] == "You already have an account" and mail["to"] == "ann@example.org"


@pytest.mark.parametrize("hidden", ["\u200b", "\u200d", "\u202e", "\u2066", "\u00ad", "\ufeff", "\x07"])
def test_an_address_with_an_invisible_or_control_character_is_refused(tmp_path, hidden):
    with pytest.raises(object_signup.SignupError):
        object_signup.register(f"ann{hidden}@example.org", base_dir=tmp_path)
    assert object_identity.list_users(base_dir=tmp_path) == []


def test_sign_in_and_reset_find_a_user_by_a_lookalike_spelling(open_signup):
    data_dir = open_signup
    _active(data_dir, "ann", "ann@example.org")
    _, headers, _ = _post("/login", {"email": FULLWIDTH_ANN, "password": PASSWORD})
    assert headers[b"location"] == b"/"
    assert object_signup.reset_candidate(FULLWIDTH_ANN, base_dir=data_dir)["user_id"] == "ann"


def test_a_user_stored_under_a_lookalike_form_is_still_found(open_signup):
    """No migration: stored addresses are folded when compared, so a user saved under any form is found by
    that form and by its plain one."""
    data_dir = open_signup
    _active(data_dir, "ann", FULLWIDTH_ANN)
    for typed in (FULLWIDTH_ANN, "ann@example.org"):
        _, headers, _ = _post("/login", {"email": typed, "password": PASSWORD})
        assert headers[b"location"] == b"/", typed
    assert object_signup.register("ann@example.org", base_dir=data_dir)["outcome"] == "exists"


def test_two_users_stored_before_folding_each_keep_signing_in(open_signup):
    """Two users stored under addresses that now share a key are not locked out as ambiguous: the spelling
    each was stored under still finds exactly that user."""
    data_dir = open_signup
    _active(data_dir, "plain", "ann@example.org", "plain password 1")
    _active(data_dir, "wide", FULLWIDTH_ANN, "wide password 22")
    _, headers, _ = _post("/login", {"email": "ann@example.org", "password": "plain password 1"})
    assert headers[b"location"] == b"/"
    _, headers, _ = _post("/login", {"email": FULLWIDTH_ANN, "password": "wide password 22"})
    assert headers[b"location"] == b"/"
    assert object_signup.reset_candidate("ANN@example.org", base_dir=data_dir)["user_id"] == "plain"
    assert object_signup.reset_candidate(FULLWIDTH_ANN, base_dir=data_dir)["user_id"] == "wide"
    # a third spelling names both, so it names nobody
    assert object_signup.reset_candidate("\uff41\uff4e\uff4e@example.org", base_dir=data_dir) is None


def test_the_login_lockout_counts_lookalike_spellings_together(open_signup, monkeypatch):
    data_dir = open_signup
    monkeypatch.setenv(object_server.LOGIN_LOCKOUT_ATTEMPTS_ENV, "2")
    _active(data_dir, "ann", "ann@example.org")
    _post("/login", {"email": "ann@example.org", "password": "wrong password"})
    _post("/login", {"email": FULLWIDTH_ANN, "password": "wrong password"})
    _, headers, _ = _post("/login", {"email": "ann@example.org", "password": PASSWORD})
    assert headers[b"location"] == b"/login?error=locked"
    assert object_server._lockout_identifier(FULLWIDTH_ANN) == "ann@example.org"


def test_a_signup_never_inherits_a_password_left_under_its_new_id(tmp_path, monkeypatch):
    object_credentials.set_password("recycled-id", "the old owner's pass", base_dir=tmp_path)
    monkeypatch.setattr(object_identity.object_ids, "new_uuid4", lambda: "recycled-id")
    user = object_signup.register("ann@example.org", base_dir=tmp_path)["user"]
    assert user["user_id"] == "recycled-id" and user["status"] == "pending"
    assert not object_credentials.has_password("recycled-id", base_dir=tmp_path)


# ---- the lockout when the ops log can't be read --------------------------------


def test_an_unreadable_ops_log_lets_sign_in_through_but_tells_the_operator(open_signup, monkeypatch, caplog, capsys):
    """Fail-open is the owner's decision and stays; what changes is that it is no longer silent."""
    data_dir = open_signup
    monkeypatch.setenv(object_server.LOGIN_LOCKOUT_ATTEMPTS_ENV, "2")
    _active(data_dir, "ann", "ann@example.org")
    real_read = object_server.object_ops_log.read_events

    def unreadable(*args, **kwargs):
        raise OSError("ops log is unreadable")

    monkeypatch.setattr(object_server.object_ops_log, "read_events", unreadable)
    assert object_server._login_lockout_alert() is None

    with caplog.at_level("ERROR", logger="dbbasic.object_server"):
        for _ in range(4):
            _post("/login", {"email": "ann@example.org", "password": "wrong password"})
        _, headers, _ = _post("/login", {"email": "ann@example.org", "password": PASSWORD})
    assert headers[b"location"] == b"/"                     # still fail-open: no lockout without the count

    # one warning for five sign-ins, not one each
    warnings = [r for r in caplog.records if "Sign-in lockout is not working" in r.getMessage()]
    assert len(warnings) == 1 and "ops log is unreadable" in warnings[0].getMessage()
    assert "1 sign-in attempt(s)" in warnings[0].getMessage()             # the first one warns at once
    assert capsys.readouterr().err.count("Sign-in lockout is not working") == 1
    alert = object_server._login_lockout_alert()
    assert alert and "5 time(s)" in alert and "ops log is unreadable" in alert
    assert alert in object_server._admin_status_payload()["alerts"]

    # after the quiet period the next one warns again, counting the four held back and itself
    monkeypatch.setattr(object_server, "LOGIN_LOCKOUT_ALERT_SECONDS", 0.0)
    caplog.clear()
    with caplog.at_level("ERROR", logger="dbbasic.object_server"):
        _post("/login", {"email": "ann@example.org", "password": "wrong password"})
    (again,) = [r for r in caplog.records if "Sign-in lockout is not working" in r.getMessage()]
    assert "5 sign-in attempt(s)" in again.getMessage()

    # a read that works again ends the alert
    monkeypatch.setattr(object_server.object_ops_log, "read_events", real_read)
    _post("/login", {"email": "ann@example.org", "password": PASSWORD})
    assert object_server._login_lockout_alert() is None
    assert object_server._login_lockout_alert() not in object_server._admin_status_payload()["alerts"]
