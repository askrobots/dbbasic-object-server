"""Changing an account's subscriptions: the supported operation for billing.

Before: nothing changed what an account is subscribed to except a hand edit
of the subscriptions column of accounts.tsv (or a billing integration doing
the same), with no validation and no record of who did it.

Now PUT|POST /identity/accounts/{id}/subscriptions, the
set-account-subscriptions CLI command and
object_identity.set_account_subscriptions replace the account's list. Input
is validated, the write is atomic, and every change leaves an
account_subscriptions_set ops line with the actor and the list before and
after. Sessions read the account row on every request, so a change applies
to signed-in members on their next request and nobody is signed out. API keys
carry only the user's own subscriptions, never the account's (unchanged).

Everything runs through the ASGI app, with enforcement on and off.
"""

import pathlib

import pytest

from test_account_disable import (  # noqa: F401 -- data is a fixture
    PASSWORD,
    add_account,
    add_user,
    admin_session,
    call,
    can_read,
    data,
    enforced,
    login,
    new_key,
    seen,
    stored_session,
)

import object_identity
import object_identity_cli
import object_ops_log


def set_subscriptions(account_id, subscriptions, **auth):
    return call("PUT", f"/identity/accounts/{account_id}/subscriptions",
                {"subscriptions": subscriptions}, **(auth or {"admin": True}))


def account_subscriptions(data, account_id="acme"):
    return object_identity.get_account(account_id, base_dir=data)["subscriptions"]


def ops_lines(data):
    return object_ops_log.read_events(base_dir=data, kind="auth", event="account_subscriptions_set")


# ---- the change applies on the next request, nobody signed out ---------------

def test_a_change_applies_to_signed_in_members_on_the_next_request(data):
    add_account("acme", ["pro"])
    add_user("bob", "acme")
    by_login, by_admin = login("bob"), admin_session("bob")
    key = new_key("bob")
    for token in (by_login, by_admin):
        assert seen(token) == ("bob", "acme", ["pro"])
        if enforced():
            assert can_read(token, "reports")

    status, result = set_subscriptions("acme", [])           # billing lapse
    assert status == 200, result
    assert result["before"] == ["pro"] and result["after"] == [] and result["changed"] is True
    assert result["account"]["subscriptions"] == []
    for token in (by_login, by_admin):
        assert seen(token) == ("bob", "acme", [])             # still signed in
        assert not stored_session(data, token).revoked_at
        if enforced():
            assert not can_read(token, "reports")
            assert can_read(token, "notes") and can_read(token, "ledger")
    assert seen(key) == ("bob", "acme", [])                  # keys never had them

    status, result = set_subscriptions("acme", ["pro", "team"])  # paid again
    assert status == 200 and result["before"] == [] and result["after"] == ["pro", "team"]
    for token in (by_login, by_admin):
        assert seen(token) == ("bob", "acme", ["pro", "team"])
        if enforced():
            assert can_read(token, "reports")
    assert seen(key) == ("bob", "acme", [])


def test_user_and_account_subscriptions_combine_as_a_union_and_the_account_list_never_removes_the_users(data):
    """_current_subscriptions: the user's own names first, then the
    account's, without duplicates. The account's list is the only thing this
    operation changes; a name the user holds on their own row stays."""
    add_account("acme", ["pro"])
    status, payload = call("POST", "/identity/users",
                           {"user_id": "bob", "account_id": "acme", "subscriptions": ["beta", "pro"]}, admin=True)
    assert status == 201, payload
    call("POST", "/identity/users/bob/password", {"password": PASSWORD}, admin=True)
    token = login("bob")
    assert seen(token) == ("bob", "acme", ["beta", "pro"])
    set_subscriptions("acme", ["team", "pro"])
    assert seen(token) == ("bob", "acme", ["beta", "pro", "team"])
    set_subscriptions("acme", [])
    assert seen(token) == ("bob", "acme", ["beta", "pro"])   # the user's own row


def test_a_session_minted_with_explicit_subscriptions_stays_capped_by_them(data):
    """A narrowed session (POST /identity/sessions with subscriptions) keeps
    only what it was minted with that the user still holds: removing the
    account's name drops it, putting it back restores it, and a name the
    session was never given does not appear."""
    add_account("acme", ["pro"])
    add_user("bob", "acme")
    status, payload = call("POST", "/identity/sessions", {"user_id": "bob", "subscriptions": ["pro"]}, admin=True)
    assert status == 201, payload
    token = payload["token"]
    assert seen(token) == ("bob", "acme", ["pro"])
    set_subscriptions("acme", [])
    assert seen(token) == ("bob", "acme", [])
    set_subscriptions("acme", ["pro", "team"])
    assert seen(token) == ("bob", "acme", ["pro"])


def test_other_accounts_and_users_without_an_account_are_untouched(data):
    add_account("acme", ["pro"])
    add_account("globex", ["pro"])
    add_user("gail", "globex")
    add_user("nina")
    gail, nina = login("gail"), login("nina")
    set_subscriptions("acme", [])
    assert seen(gail) == ("gail", "globex", ["pro"])
    assert seen(nina) == ("nina", None, [])


# ---- the audit line ----------------------------------------------------------

def test_every_change_is_logged_with_the_actor_and_the_lists_before_and_after(data):
    add_account("acme", ["pro"])
    add_account("ops")
    add_user("carol", "ops", roles=["admin"])
    carol = login("carol")

    status, _ = set_subscriptions("acme", ["pro", "team"])
    assert status == 200
    status, _ = set_subscriptions("acme", ["team"], token=carol)
    assert status == 200
    status, result = set_subscriptions("acme", ["team"])     # no change
    assert status == 200 and result["changed"] is False

    lines = ops_lines(data)
    assert len(lines) == 3
    third, second, first = lines                             # newest first
    assert first["identifier"] == "acme"
    assert first["user_id"] == "admin_token" and first["auth_method"] == "admin_token"
    assert first["before"] == ["pro"] and first["after"] == ["pro", "team"]
    assert first["label"] == "before=pro after=pro,team"
    assert second["user_id"] == "carol" and second["auth_method"] == "admin_session"
    assert second["before"] == ["pro", "team"] and second["after"] == ["team"]
    assert third["changed"] is False


def test_a_direct_call_is_audited_too(data):
    """A billing integration calling the function, not the route."""
    add_account("acme")
    result = object_identity.set_account_subscriptions(
        "acme", ["pro"], actor="billing-sync", actor_method="billing", base_dir=data)
    assert result["after"] == ["pro"]
    [line] = ops_lines(data)
    assert line["user_id"] == "billing-sync" and line["auth_method"] == "billing"
    assert line["before"] == [] and line["after"] == ["pro"]
    with pytest.raises(ValueError):
        object_identity.set_account_subscriptions("acme", [], actor="", actor_method="billing", base_dir=data)


# ---- validation, gate, errors -------------------------------------------------

@pytest.mark.parametrize(
    "body, expected",
    [
        ({}, 400),
        ({"subscriptions": "pro"}, 400),                    # not a list
        ({"subscriptions": "pro,team"}, 400),
        ({"subscriptions": None}, 400),
        ({"subscriptions": [1]}, 400),
        ({"subscriptions": [""]}, 400),
        ({"subscriptions": ["has space"]}, 400),
        ({"subscriptions": ["a,b"]}, 400),
        ({"subscriptions": [" pro"]}, 400),
        ({"subscriptions": ["-pro"]}, 400),
        ({"subscriptions": ["pro\n"]}, 400),
        ({"subscriptions": ["x" * 65]}, 400),
        ({"subscriptions": [f"s{n}" for n in range(65)]}, 400),
        ({"subscriptions": ["pro", "pro"]}, 400),           # duplicates refused, not merged
        ({"subscriptions": ["pro"], "status": "active"}, 400),
    ],
)
def test_bad_input_is_refused_and_changes_nothing(data, body, expected):
    add_account("acme", ["pro"])
    status, payload = call("PUT", "/identity/accounts/acme/subscriptions", body, admin=True)
    assert status == expected, payload
    assert account_subscriptions(data) == ["pro"]
    assert ops_lines(data) == []


def test_the_limits_themselves_are_accepted(data):
    add_account("acme")
    names = ["x" * 64] + [f"plan-{n}.v2:eu@b+c_d" for n in range(63)]
    status, result = set_subscriptions("acme", names)
    assert status == 200, result
    assert account_subscriptions(data) == names


@pytest.mark.parametrize(
    "method, path, expected",
    [
        ("PUT", "/identity/accounts/nope/subscriptions", 404),
        ("GET", "/identity/accounts/acme/subscriptions", 405),
        ("DELETE", "/identity/accounts/acme/subscriptions", 405),
        ("PUT", "/admin/identity/accounts/acme/subscriptions", 405),
    ],
)
def test_the_route_refuses_other_methods_and_unknown_accounts(data, method, path, expected):
    add_account("acme", ["pro"])
    body = {"subscriptions": []} if method == "PUT" else None
    status, _ = call(method, path, body, admin=True)
    assert status == expected
    assert account_subscriptions(data) == ["pro"]


def test_the_route_has_the_status_routes_gate(data):
    """The admin token, or an admin-role session: the same gate as
    /identity/accounts/{id}/status. A member's own session, any token that
    is not one of those, and no token are refused."""
    add_account("acme", ["pro"])
    add_user("bob", "acme", roles=["staff"])
    bob, key = login("bob"), new_key("bob")
    for auth in ({"token": bob}, {"token": key}, {"token": "nonsense"}, {"headers": ()}):
        status, _ = set_subscriptions("acme", ["pro", "enterprise"], **auth)
        assert status in (401, 403)
        status, _ = call("PUT", "/identity/accounts/acme/status", {"status": "disabled"}, **auth)
        assert status in (401, 403)
    assert account_subscriptions(data) == ["pro"]
    assert ops_lines(data) == []


def test_a_target_row_that_does_not_parse_is_refused_and_other_broken_rows_are_kept(data):
    add_account("acme", ["pro"])
    add_account("globex", ["pro"])
    path = object_identity.accounts_path(data)
    lines = path.read_text().splitlines(keepends=True)
    path.write_text("".join(line.replace("\tactive\t", "\tsuspended\t") if line.startswith("globex\t") else line
                            for line in lines))
    status, payload = set_subscriptions("globex", [])
    assert status == 400 and "fix it by hand" in payload["error"], payload
    status, _ = set_subscriptions("acme", ["team"])
    assert status == 200
    text = path.read_text()
    assert "globex\t\tsuspended\t" in text and '"[""pro""]"' in text
    assert account_subscriptions(data) == ["team"]


def test_a_failed_write_leaves_the_file_as_it_was(data, monkeypatch):
    add_account("acme", ["pro"])
    path = object_identity.accounts_path(data)
    before = path.read_text()
    real = pathlib.Path.replace

    def broken(self, target):
        if pathlib.Path(target) == path:
            raise OSError("disk full")
        return real(self, target)

    monkeypatch.setattr(pathlib.Path, "replace", broken)
    status, payload = set_subscriptions("acme", [])
    assert status == 503 and payload["code"] == "identity_store_unavailable", payload
    monkeypatch.setattr(pathlib.Path, "replace", real)
    assert path.read_text() == before
    assert ops_lines(data) == []


def test_duplicate_rows_for_one_account_are_all_rewritten(data):
    """A duplicated row is read as the intersection of its rows'
    subscriptions; setting the list rewrites every row, so what is set is
    what the resolvers read."""
    add_account("acme", ["pro"])
    add_user("bob", "acme")
    path = object_identity.accounts_path(data)
    header, row = path.read_text().splitlines(keepends=True)
    path.write_text(header + row + row.replace('"[""pro""]"', '"[""pro"",""team""]"'))
    token = login("bob")
    assert seen(token) == ("bob", "acme", ["pro"])
    status, result = set_subscriptions("acme", ["team"])
    assert status == 200 and result["before"] == ["pro"], result
    assert seen(token) == ("bob", "acme", ["team"])
    assert path.read_text().count('"[""team""]"') == 2


# ---- the CLI -----------------------------------------------------------------

def test_the_cli_sets_and_clears_an_account_s_subscriptions(data, capsys):
    add_account("acme", ["pro"])
    add_user("bob", "acme")
    token = login("bob")
    cli = ["--data-dir", str(data), "set-account-subscriptions", "--account-id", "acme"]

    assert object_identity_cli.main([*cli, "--subscriptions", "pro,team"]) == 0
    assert "Account acme subscriptions: pro -> pro,team" in capsys.readouterr().out
    assert seen(token) == ("bob", "acme", ["pro", "team"])

    assert object_identity_cli.main([*cli, "--subscriptions", ""]) == 0
    assert "Account acme subscriptions: pro,team -> (none)" in capsys.readouterr().out
    assert seen(token) == ("bob", "acme", [])
    assert not stored_session(data, token).revoked_at

    assert object_identity_cli.main([*cli, "--subscriptions", ""]) == 0
    assert "unchanged" in capsys.readouterr().out

    assert object_identity_cli.main([*cli, "--subscriptions", "pro,pro"]) == 1
    assert "twice" in capsys.readouterr().err
    assert object_identity_cli.main(["--data-dir", str(data), "set-account-subscriptions",
                                     "--account-id", "nope", "--subscriptions", "pro"]) == 1
    lines = ops_lines(data)
    assert len(lines) == 3 and all(line["auth_method"] == "cli" for line in lines)
    assert all(line["user_id"].startswith("cli") for line in lines)
