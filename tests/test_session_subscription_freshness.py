"""A session's subscriptions and account are the user's current ones.

Sessions read their roles from the user's row on every request
(test_session_role_freshness), but still copied the user's subscriptions
(merged with their account's) and account id when they were minted. So a
cancelled subscription, user's or account's, kept matching ``subscription:``
rules until the session expired, and a user moved to another account, or
taken out of one, kept the old account (``account:`` rules, ``$account_id``
row filters) until they signed in again.

Now both come from the same stat-cached users.tsv parse as the roles, plus a
stat-cached accounts.tsv parse for the account's subscriptions, under the
same roles_from rules: a session minted from the user's row follows it; one
minted with explicit roles or subscriptions, or an older row, is capped by
it; an ad hoc session for an unregistered id keeps what it has. API keys
already read the user's row on every request; they are checked here so that
stays true.

Everything runs through the ASGI app, with enforcement on and off.
"""

import json
from dataclasses import replace

import pytest

from test_object_server import save_permission_policy, write_records
from test_session_role_freshness import (  # noqa: F401 -- the shared fixture
    _strip_column,
    age_identity_files,
    call,
    change_user,
    data,
    enforced,
    new_key,
    new_session,
    stored_session,
)

import object_identity

POLICY = {
    "access_mode": "role_based",
    "admin_roles": ["admin"],
    "rules": [
        {"effect": "allow", "principal": "subscription:pro", "actions": ["read"],
         "collection": "reports", "reason": "pro subscribers read reports"},
        {"effect": "allow", "principal": "account:acme", "actions": ["read"],
         "collection": "ledger", "reason": "acme members read the ledger"},
    ],
}


@pytest.fixture
def box(data):
    for name in ("reports", "ledger"):
        write_records(data, name, "id\ttitle\nr1\thello\n")
        schema = data / "schemas" / f"{name}.json"
        schema.write_text(json.dumps({"fields": [{"name": "id"}, {"name": "title"}]}))
    save_permission_policy(data, POLICY)
    return data


def add_account(account_id, subscriptions=(), status="active"):
    body = {"account_id": account_id, "subscriptions": list(subscriptions), "status": status}
    status_code, payload = call("POST", "/identity/accounts", body, admin=True)
    assert status_code == 201, payload


def add_member(user_id, account_id=None, subscriptions=(), roles=()):
    body = {"user_id": user_id, "roles": list(roles), "subscriptions": list(subscriptions)}
    if account_id:
        body["account_id"] = account_id
    status_code, payload = call("POST", "/identity/users", body, admin=True)
    assert status_code == 201, payload


def change_account(data, account_id, **fields):
    """A hand edit / another process: there is no account update route."""
    path = object_identity.accounts_path(data)
    accounts = [
        replace(account, **fields) if account.account_id == account_id else account
        for account in object_identity._read_accounts(path)
    ]
    object_identity._write_accounts(path, accounts)


def seen(token):
    """(user_id, account_id, subscriptions) the server sees for a credential."""
    status_code, payload = call("GET", "/identity", token=token)
    assert status_code == 200, payload
    subject = payload["subject"]
    return subject["user_id"], subject["account_id"], subject["subscriptions"]


def can_read(token, collection):
    status_code, _ = call("GET", f"/collections/{collection}/records", token=token)
    assert status_code in (200, 401, 403), status_code
    return status_code == 200


# ---- subscriptions -----------------------------------------------------------

def test_a_cancelled_user_subscription_stops_matching_on_the_next_request(box):
    add_member("bob", subscriptions=["pro", "news"])
    session, key = new_session("bob"), new_key("bob")
    assert seen(session) == ("bob", None, ["pro", "news"])
    if enforced():
        assert can_read(session, "reports") and can_read(key, "reports")

    change_user(box, subscriptions=("news",))  # cancelled elsewhere: no revocation
    for token in (session, key):
        assert seen(token) == ("bob", None, ["news"])
        if enforced():
            assert not can_read(token, "reports")

    change_user(box, subscriptions=("news", "pro"))  # bought again: no new sign-in
    assert seen(session) == ("bob", None, ["news", "pro"])
    if enforced():
        assert can_read(session, "reports")


def test_a_cancelled_account_subscription_stops_matching_on_the_next_request(box):
    add_account("acme", ["pro"])
    add_member("bob", "acme", subscriptions=["news"])
    session = new_session("bob")
    assert seen(session) == ("bob", "acme", ["news", "pro"])
    if enforced():
        assert can_read(session, "reports")

    change_account(box, "acme", subscriptions=())
    assert seen(session) == ("bob", "acme", ["news"])
    if enforced():
        assert not can_read(session, "reports")


def test_a_disabled_account_contributes_no_subscriptions(box):
    """A disabled account could not mint the session; it does not keep
    paying for one it already has either. It used to leave the session
    signed in with no subscriptions; now (test_account_disable) a disabled
    account refuses its users' sessions outright, and a disable written by
    hand ends the session when it is next presented."""
    add_account("acme", ["pro"])
    add_member("bob", "acme")
    session = new_session("bob")
    change_account(box, "acme", status="disabled")
    assert seen(session) == (None, None, [])
    if enforced():
        assert not can_read(session, "reports")
    assert stored_session(box, session).revoked_at


def test_an_explicit_subscription_session_is_capped_by_the_user(box):
    """The admin route can mint a session with chosen subscriptions: it keeps
    them less any the user no longer has, and is never widened."""
    add_member("bob", subscriptions=["pro", "news"])
    narrow = new_session("bob", subscriptions=["news"])
    wide = new_session("bob", subscriptions=["pro", "news", "gold"])
    assert stored_session(box, narrow).roles_from == object_identity.ROLES_FROM_SESSION
    assert seen(narrow) == ("bob", None, ["news"])
    assert seen(wide) == ("bob", None, ["pro", "news"])

    change_user(box, subscriptions=("news",))
    assert seen(wide) == ("bob", None, ["news"])
    if enforced():
        assert not can_read(wide, "reports")

    change_user(box, subscriptions=("pro", "news", "gold"))
    assert seen(narrow) == ("bob", None, ["news"])  # a narrowed session is not widened
    assert seen(wide) == ("bob", None, ["pro", "news", "gold"])


# ---- account -----------------------------------------------------------------

def test_a_user_moved_to_another_account_is_seen_in_the_new_one(box):
    add_account("acme", ["pro"])
    add_account("globex")
    add_member("bob", "acme")
    session, key = new_session("bob"), new_key("bob")
    if enforced():
        assert can_read(session, "ledger") and can_read(session, "reports")

    change_user(box, account_id="globex")
    for token in (session, key):
        assert seen(token)[:2] == ("bob", "globex")
        if enforced():
            assert not can_read(token, "ledger")
    assert seen(session) == ("bob", "globex", [])  # acme's subscription went with acme
    if enforced():
        assert not can_read(session, "reports")


def test_a_user_taken_out_of_an_account_has_none(box):
    add_account("acme", ["pro"])
    add_member("bob", "acme")
    session = new_session("bob")
    change_user(box, account_id=None)
    assert seen(session) == ("bob", None, [])
    if enforced():
        assert not can_read(session, "ledger")


def test_an_explicit_session_loses_an_account_the_user_left_and_gains_none(box):
    add_account("acme")
    add_account("globex")
    add_member("bob", "acme", roles=["staff"])
    session = new_session("bob", roles=["staff"])
    assert seen(session)[:2] == ("bob", "acme")
    change_user(box, account_id="globex")
    assert seen(session)[:2] == ("bob", None)
    change_user(box, account_id="acme")
    assert seen(session)[:2] == ("bob", "acme")


# ---- older rows, ad hoc sessions, failures, cost -----------------------------

def test_a_session_row_from_before_roles_from_is_capped_by_the_user(box):
    add_account("acme", ["pro"])
    add_account("globex", ["gold"])
    add_member("bob", "acme", subscriptions=["news"])
    session = new_session("bob")
    _strip_column(object_identity.sessions_path(box), "roles_from")
    assert stored_session(box, session).roles_from == ""

    change_account(box, "acme", subscriptions=())
    assert seen(session) == ("bob", "acme", ["news"])
    change_user(box, account_id="globex")
    assert seen(session) == ("bob", None, ["news"])  # capped: loses acme, does not gain globex or gold
    if enforced():
        assert not can_read(session, "ledger")


def test_an_ad_hoc_session_for_an_unregistered_id_keeps_what_it_was_given(box):
    """Unchanged: nothing to compare against."""
    session = new_session("ghost", account_id="acme", subscriptions=["pro"])
    assert stored_session(box, session).roles_from == ""
    assert seen(session) == ("ghost", "acme", ["pro"])
    if enforced():
        assert can_read(session, "reports") and can_read(session, "ledger")


def test_an_unreadable_accounts_file_answers_503_under_enforcement(box):
    add_account("acme", ["pro"])
    add_member("bob", "acme")
    session = new_session("bob")
    accounts = object_identity.accounts_path(box)
    accounts.unlink()
    accounts.mkdir()
    status_code, payload = call("GET", "/collections/reports/records", token=session)
    if enforced():
        assert status_code == 503 and payload["code"] == "identity_store_unavailable"
    else:
        assert seen(session) == (None, None, [])
    assert not stored_session(box, session).revoked_at


def test_resolving_a_session_does_not_re_read_accounts_tsv_when_unchanged(box, monkeypatch):
    # Aging mtime no longer makes a just-written file cacheable (ctime is judged
    # too), so switch the racy window off: this test is about unchanged files.
    monkeypatch.setattr(object_identity, "_SESSION_CACHE_RACY_NS", 0)
    add_account("acme", ["pro"])
    add_member("bob", "acme")
    session = new_session("bob")
    age_identity_files(box)
    assert object_identity.resolve_session_token(session, base_dir=box).subscriptions == ("pro",)
    parses = []
    real = object_identity._parse_account_records
    monkeypatch.setattr(object_identity, "_parse_account_records", lambda path: parses.append(path) or real(path))
    for _ in range(5):
        assert object_identity.resolve_session_token(session, base_dir=box).subscriptions == ("pro",)
    assert parses == []
    change_account(box, "acme", subscriptions=())
    assert object_identity.resolve_session_token(session, base_dir=box).subscriptions == ()
    assert len(parses) == 1
