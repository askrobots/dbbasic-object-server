"""Disabling an account, and why a billing lapse is not one.

Before: there was no way to disable an account (only a hand edit of
accounts.tsv), and a disabled account only refused new sign-ins and dropped
its subscriptions. Its users kept their sessions, roles, own subscriptions,
account: rules and $account_id row filters, and API keys never looked at the
account at all.

Now PUT /identity/accounts/{id}/status (and the disable-account /
enable-account CLI commands, object_identity.set_account_status) disable and
re-enable an account. While it is disabled every session and API key of its
users is refused on each request; disabling also ends their sessions, so
re-enabling does not bring them back. API keys are kept, refused while
disabled, and work again unchanged after re-enable: deleting them would break
a customer's integrations for good over a mistaken or temporary disable. The
admin token and admins outside the account are untouched. A member who is an
admin is refused like any member, as a disabled admin user is.

A billing lapse is the account's subscription being removed: the next request
no longer matches subscription: rules, and the customer can still sign in to
pay. The first test rehearses that end to end; the second rehearses a disable.

Everything runs through the ASGI app, with enforcement on and off.
"""

import json
import os
import time
from dataclasses import replace

import pytest

from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records

import object_api_keys
import object_identity
import object_identity_cli
import object_identity_sources
import object_ops_log
import object_server

PASSWORD = "a-good-password-1"

POLICY = {
    "access_mode": "role_based",
    "admin_roles": ["admin"],
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "notes", "reason": "every signed-in user reads notes"},
        {"effect": "allow", "principal": "subscription:pro", "actions": ["read"],
         "collection": "reports", "reason": "pro subscribers read reports"},
        {"effect": "allow", "principal": "account:acme", "actions": ["read"],
         "collection": "ledger", "reason": "acme members read the ledger"},
    ],
}


@pytest.fixture(params=[True, False], ids=["enforced", "unenforced"])
def data(request, tmp_path, monkeypatch):
    data = tmp_path / "data"
    for name in ("notes", "reports", "ledger"):
        write_records(data, name, "id\ttitle\nr1\thello\n")
        schema = data / "schemas" / f"{name}.json"
        schema.parent.mkdir(parents=True, exist_ok=True)
        schema.write_text(json.dumps({"fields": [{"name": "id"}, {"name": "title"}]}))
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


def enforced():
    return os.environ.get(object_server.PERMISSION_ENFORCEMENT_ENV) == "true"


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


def add_account(account_id, subscriptions=()):
    status, payload = call("POST", "/identity/accounts",
                           {"account_id": account_id, "subscriptions": list(subscriptions)}, admin=True)
    assert status == 201, payload


def add_user(user_id, account_id=None, roles=()):
    body = {"user_id": user_id, "roles": list(roles)}
    if account_id:
        body["account_id"] = account_id
    status, payload = call("POST", "/identity/users", body, admin=True)
    assert status == 201, payload
    status, payload = call("POST", f"/identity/users/{user_id}/password", {"password": PASSWORD}, admin=True)
    assert status == 200, payload


def login(user_id):
    """A password sign-in; the token, or None when refused."""
    status, payload = call("POST", "/identity/session", {"user_id": user_id, "password": PASSWORD})
    if status == 201:
        return payload["token"]
    assert status in (401, 403), (status, payload)
    return None


def admin_session(user_id):
    status, payload = call("POST", "/identity/sessions", {"user_id": user_id}, admin=True)
    assert status == 201, payload
    return payload["token"]


def new_key(user_id):
    status, payload = call("POST", f"/identity/users/{user_id}/api-keys", {"name": "integration"}, admin=True)
    assert status == 200, payload
    return payload["token"]


def seen(token):
    """(user_id, account_id, subscriptions) the server sees for a credential."""
    status, payload = call("GET", "/identity", token=token)
    assert status == 200, payload
    subject = payload["subject"]
    return subject["user_id"], subject["account_id"], subject["subscriptions"]


def refused_as_unusable(token):
    """A member of an account whose row is broken: 403 account_unusable
    under enforcement, no credential otherwise (test_account_row_fail_closed.py)."""
    status, payload = call("GET", "/identity", token=token)
    if enforced():
        return status == 403 and payload["code"] == "account_unusable"
    return status == 200 and payload["subject"]["user_id"] is None


def can_read(token, collection):
    status, _ = call("GET", f"/collections/{collection}/records", token=token)
    assert status in (200, 401, 403), status
    return status == 200


def is_admin(token):
    status, _ = call("GET", "/identity/users", token=token)
    assert status in (200, 401, 403), status
    return status == 200


def set_status(account_id, status, **auth):
    return call("PUT", f"/identity/accounts/{account_id}/status", {"status": status}, **(auth or {"admin": True}))


def change_account(data, account_id, **fields):
    """A write by another process or by hand (the supported way is
    set_account_subscriptions; test_account_subscriptions.py)."""
    path = object_identity.accounts_path(data)
    accounts = [
        replace(account, **fields) if account.account_id == account_id else account
        for account in object_identity._read_accounts(path)
    ]
    object_identity._write_accounts(path, accounts)


def stored_session(data, token):
    wanted = object_identity.hash_token(token)
    [row] = [s for s in object_identity._read_sessions(object_identity.sessions_path(data)) if s.token_hash == wanted]
    return row


def key_ids(data, user_id="bob"):
    return [k["key_id"] for k in object_api_keys.list_api_keys(user_id, base_dir=data)]


def acme_with_bob():
    """acme pays for pro; bob is in it, signed in twice, with one API key."""
    add_account("acme", ["pro"])
    add_user("bob", "acme", roles=["staff"])
    sessions = [login("bob"), admin_session("bob")]
    key = new_key("bob")
    for token in sessions:
        assert seen(token) == ("bob", "acme", ["pro"])
    # A key has the user's own subscriptions, not the account's (as before).
    assert seen(key) == ("bob", "acme", [])
    return sessions, key


# ---- the two rehearsals ------------------------------------------------------

def test_a_billing_lapse_removes_the_subscription_and_leaves_the_customer_signed_in(data):
    """Non-payment is not a disable: the operator (or the billing
    integration) removes the account's subscription. The next request no
    longer matches the subscription rule; the user stays signed in, can sign
    in fresh to pay, and still has the account. Restoring the subscription
    applies on the next request with no new sign-in."""
    (session, _), key = acme_with_bob()
    if enforced():
        assert can_read(session, "reports")

    change_account(data, "acme", subscriptions=())

    fresh = login("bob")
    assert fresh is not None                             # can still sign in to pay
    for token in (session, fresh):
        assert seen(token) == ("bob", "acme", [])        # signed in, no longer pro
        if enforced():
            assert not can_read(token, "reports")
            assert can_read(token, "notes") and can_read(token, "ledger")
    assert seen(key)[:2] == ("bob", "acme")              # the key still works
    assert not stored_session(data, session).revoked_at

    change_account(data, "acme", subscriptions=("pro",))  # paid again
    for token in (session, fresh):
        assert seen(token) == ("bob", "acme", ["pro"])
        if enforced():
            assert can_read(token, "reports")


def test_disabling_an_account_ends_sessions_refuses_keys_and_re_enabling_restores_keys_only(data):
    sessions, key = acme_with_bob()
    [key_id] = key_ids(data)

    status, result = set_status("acme", "disabled")
    assert status == 200, result
    assert result["account"]["status"] == "disabled"
    assert result["sessions_revoked"] == 2

    for token in sessions:
        assert seen(token) == (None, None, [])
        assert stored_session(data, token).revoked_at   # ended, not only refused
    assert seen(key) == (None, None, [])                 # refused ...
    assert key_ids(data) == [key_id]                     # ... but still there
    assert login("bob") is None                          # no new sign-in
    if enforced():
        for token in (*sessions, key):
            assert not can_read(token, "notes")
            assert not can_read(token, "ledger")

    [line] = object_ops_log.read_events(base_dir=data, kind="auth", event="account_status_set")
    assert line["identifier"] == "acme" and line["auth_method"] == "admin_token"
    assert line["user_id"] == "admin_token"
    assert line["label"] == "status=disabled sessions_revoked=2"

    status, result = set_status("acme", "active")
    assert status == 200 and result["sessions_revoked"] == 0, result

    fresh = login("bob")
    assert fresh is not None and seen(fresh) == ("bob", "acme", ["pro"])
    assert seen(key) == ("bob", "acme", [])              # the same key, unchanged
    assert key_ids(data) == [key_id]
    for token in sessions:
        assert seen(token) == (None, None, [])           # no session is restored
    if enforced():
        assert can_read(fresh, "reports") and can_read(key, "ledger")


# ---- who is and is not affected ----------------------------------------------

def test_admins_outside_the_account_and_the_admin_token_are_untouched(data):
    """An operator cannot lock themselves out by disabling an account they
    are not in. An admin who IS a member is refused like any member: the
    same as a disabled user who holds the admin role."""
    add_account("acme")
    add_account("ops")
    add_user("bob", "acme")
    add_user("carol", "ops", roles=["admin"])
    add_user("dave", "acme", roles=["admin"])
    add_user("erin", roles=["admin"])                    # no account at all
    carol, dave, erin = login("carol"), login("dave"), login("erin")
    assert is_admin(carol) and is_admin(dave) and is_admin(erin)

    status, result = set_status("acme", "disabled", token=carol)
    assert status == 200 and result["sessions_revoked"] == 1, result  # dave's
    [line] = object_ops_log.read_events(base_dir=data, kind="auth", event="account_status_set")
    assert line["user_id"] == "carol" and line["auth_method"] == "admin_session"

    assert is_admin(carol) and is_admin(erin)
    assert not is_admin(dave) and seen(dave) == (None, None, [])
    assert login("dave") is None
    status, _ = call("GET", "/identity/accounts", admin=True)
    assert status == 200
    status, result = set_status("acme", "active", token=erin)
    assert status == 200, result
    assert is_admin(login("dave"))


def test_other_accounts_and_users_without_an_account_are_untouched(data):
    add_account("acme")
    add_account("globex")
    add_user("bob", "acme")
    add_user("gail", "globex")
    add_user("nina")
    tokens = {name: (login(name), new_key(name)) for name in ("gail", "nina")}
    set_status("acme", "disabled")
    for name, (session, key) in tokens.items():
        assert seen(session)[0] == name and seen(key)[0] == name
        assert not stored_session(data, session).revoked_at


def test_a_session_minted_naming_the_account_for_an_unregistered_id_is_refused_and_ended(data):
    add_account("acme", ["pro"])
    status, payload = call("POST", "/identity/sessions", {"user_id": "gateway-user", "account_id": "acme"}, admin=True)
    assert status == 201, payload
    token = payload["token"]
    assert seen(token) == ("gateway-user", "acme", ["pro"])
    status, result = set_status("acme", "disabled")
    assert result["sessions_revoked"] == 1
    assert seen(token) == (None, None, [])


def test_a_member_of_a_disabled_account_is_issued_no_new_key_or_session(data):
    add_account("acme")
    add_user("bob", "acme")
    set_status("acme", "disabled")
    status, payload = call("POST", "/identity/users/bob/api-keys", {"name": "x"}, admin=True)
    assert status == 400 and "Account is not active" in payload["error"], payload
    status, payload = call("POST", "/identity/sessions", {"user_id": "bob"}, admin=True)
    assert status == 400, payload
    assert key_ids(data) == []


# ---- disables written elsewhere, broken rows, unreadable files ----------------

def test_a_disable_written_by_hand_refuses_on_the_next_request(data):
    """accounts.tsv edited by hand or by another process: refused at once,
    the session ended when next presented, the key never deleted."""
    (session, _), key = acme_with_bob()
    change_account(data, "acme", status="disabled")
    assert seen(session) == (None, None, []) and seen(key) == (None, None, [])
    assert stored_session(data, session).revoked_at
    assert len(key_ids(data)) == 1
    change_account(data, "acme", status="active")
    assert seen(key)[0] == "bob" and seen(session) == (None, None, [])


def test_an_account_row_that_does_not_parse_refuses_without_ending_anything(data):
    (session, _), key = acme_with_bob()
    path = object_identity.accounts_path(data)
    good = path.read_text()
    path.write_text(good.replace("\tactive\t", "\tsuspended\t"))
    assert refused_as_unusable(session) and refused_as_unusable(key)
    assert not stored_session(data, session).revoked_at and len(key_ids(data)) == 1
    path.write_text(good)
    assert seen(session)[0] == "bob" and seen(key)[0] == "bob"


def test_the_status_route_keeps_account_rows_it_cannot_parse(data):
    """A rewrite through the parsed rows would drop a hand-edited
    'suspended' row, and an account with no row refuses nobody."""
    add_account("acme")
    add_account("globex")
    add_user("gail", "globex")
    gail = login("gail")
    path = object_identity.accounts_path(data)
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(line.replace("\tactive\t", "\tsuspended\t") if line.startswith("globex\t") else line
                            for line in lines))
    status, result = set_status("acme", "disabled")
    assert status == 200, result
    assert "globex\t\tsuspended\t" in path.read_text()
    assert object_identity.account_refuses("globex", base_dir=data)
    assert refused_as_unusable(gail)


def test_an_unreadable_accounts_file_is_503_for_a_key_under_enforcement_and_deletes_nothing(data):
    _, key = acme_with_bob()
    path = object_identity.accounts_path(data)
    path.unlink()
    path.mkdir()
    status, payload = call("GET", "/collections/notes/records", token=key)
    if enforced():
        assert status == 503 and payload["code"] == "identity_store_unavailable"
    else:
        assert seen(key) == (None, None, [])
    assert len(key_ids(data)) == 1


def test_resolving_a_key_does_not_re_read_accounts_tsv_when_unchanged(data, monkeypatch):
    # Aging mtime no longer makes a just-written file cacheable (ctime is judged
    # too), so switch the racy window off: this test is about unchanged files.
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 0)
    _, key = acme_with_bob()
    old = time.time() - 600
    for path in (data / "identity").glob("*.tsv"):
        os.utime(path, (old, old))
    assert object_api_keys.resolve_api_key(key, base_dir=data) == "bob"
    parses = []
    real = object_identity._parse_account_records
    monkeypatch.setattr(object_identity, "_parse_account_records", lambda path: parses.append(path) or real(path))
    for _ in range(5):
        assert object_api_keys.resolve_api_key(key, base_dir=data) == "bob"
    assert parses == []
    object_identity.set_account_status("acme", "disabled", base_dir=data)
    assert object_api_keys.resolve_api_key(key, base_dir=data) is None
    assert len(parses) == 1


# ---- a revocation that fails -------------------------------------------------

def test_if_the_sessions_cannot_be_ended_the_route_says_so_and_the_account_stays_disabled(data, monkeypatch):
    (session, _), key = acme_with_bob()

    real = object_identity._revoke_sessions_where

    def broken(*args, **kwargs):
        raise OSError("sessions.tsv is read-only")

    monkeypatch.setattr(object_identity, "_revoke_sessions_where", broken)
    status, payload = set_status("acme", "disabled")
    assert status == 500, payload
    assert payload["code"] == "account_sessions_not_ended" and payload["account_disabled"] is True
    assert object_identity.get_account("acme", base_dir=data)["status"] == "disabled"
    assert [line["identifier"] for line in object_ops_log.read_events(
        base_dir=data, kind="auth", event="account_sessions_not_ended")] == ["acme"]
    assert not object_ops_log.read_events(base_dir=data, kind="auth", event="account_status_set")
    # Not ended, but refused anyway: the per-request check does not depend on it.
    assert seen(session) == (None, None, []) and seen(key) == (None, None, [])
    assert not stored_session(data, session).revoked_at

    monkeypatch.setattr(object_identity, "_revoke_sessions_where", real)
    status, payload = set_status("acme", "disabled")        # the retry finishes the job
    assert status == 200 and payload["sessions_revoked"] == 2, payload
    assert stored_session(data, session).revoked_at
    assert seen(session) == (None, None, []) and seen(key) == (None, None, [])


def test_the_cli_reports_a_failed_revocation_and_exits_1(data, monkeypatch, capsys):
    acme_with_bob()
    monkeypatch.setattr(object_identity, "_revoke_sessions_where",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    assert object_identity_cli.main(["--data-dir", str(data), "disable-account", "--account-id", "acme"]) == 1
    assert "could not be ended" in capsys.readouterr().err
    assert object_identity.get_account("acme", base_dir=data)["status"] == "disabled"


# ---- the CLI and the route's edges -------------------------------------------

def test_the_cli_disables_and_enables_an_account(data, capsys):
    sessions, key = acme_with_bob()
    assert object_identity_cli.main(["--data-dir", str(data), "disable-account", "--account-id", "acme"]) == 0
    assert "Disabled account acme; 2 session(s) signed out" in capsys.readouterr().out
    assert all(seen(token) == (None, None, []) for token in (*sessions, key))
    assert object_identity_cli.main(["--data-dir", str(data), "list-accounts"]) == 0
    assert "acme\tdisabled" in capsys.readouterr().out
    assert object_identity_cli.main(["--data-dir", str(data), "enable-account", "--account-id", "acme"]) == 0
    assert "Enabled account acme" in capsys.readouterr().out
    assert seen(key)[0] == "bob" and login("bob") is not None
    assert object_identity_cli.main(["--data-dir", str(data), "enable-account", "--account-id", "nope"]) == 1


@pytest.mark.parametrize(
    "method, path, body, expected",
    [
        ("PUT", "/identity/accounts/acme/status", {"status": "frozen"}, 400),
        ("PUT", "/identity/accounts/acme/status", {}, 400),
        ("PUT", "/identity/accounts/acme/status", {"status": "disabled", "reason": "x"}, 400),
        ("PUT", "/identity/accounts/nope/status", {"status": "disabled"}, 404),
        ("GET", "/identity/accounts/acme/status", None, 405),
        ("DELETE", "/identity/accounts/acme/status", None, 405),
        ("PUT", "/admin/identity/accounts/acme/status", {"status": "disabled"}, 405),
    ],
)
def test_the_status_route_refuses_bad_requests_without_changing_anything(data, method, path, body, expected):
    add_account("acme")
    status, _ = call(method, path, body, admin=True)
    assert status == expected
    assert object_identity.get_account("acme", base_dir=data)["status"] == "active"


def test_the_status_route_is_admin_only(data):
    add_account("acme")
    add_user("bob", "acme")
    for auth in ({"token": login("bob")}, {"token": "nonsense"}, {"headers": ()}):
        status, _ = call("PUT", "/identity/accounts/acme/status", {"status": "disabled"}, **auth)
        assert status in (401, 403)
    assert object_identity.get_account("acme", base_dir=data)["status"] == "active"
    status, result = call("POST", "/identity/accounts/acme/status", {"status": "disabled"}, admin=True)
    assert status == 200 and result["account"]["status"] == "disabled"


# ---- identity vouched for by someone else ------------------------------------

def test_trusted_headers_cannot_assert_a_member_or_the_account_of_a_disabled_account(data, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    add_account("acme")
    add_user("bob", "acme")
    as_bob = [("x-dbbasic-user-id", "bob")]
    as_acme = [("x-dbbasic-user-id", "stranger"), ("x-dbbasic-account-id", "acme")]
    for headers, user_id in ((as_bob, "bob"), (as_acme, "stranger")):
        status, payload = call("GET", "/identity", headers=headers)
        assert payload["subject"]["user_id"] == user_id
    set_status("acme", "disabled")
    for headers in (as_bob, as_acme):
        status, payload = call("GET", "/identity", headers=headers)
        assert payload["subject"]["user_id"] is None and payload["auth"]["method"] == "anonymous"
