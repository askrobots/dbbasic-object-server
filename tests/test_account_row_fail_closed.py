"""A user whose account row is missing or broken is refused, cleanly.

Before: a user whose users.tsv row names an account with no row in
accounts.tsv (deleted, lost in a restore, or no accounts.tsv at all) was
treated as if the account were fine: their sessions and API keys kept full
authority. Signing in for such a user, or for one whose account row does not
parse, or with an accounts.tsv that cannot be read, was a 500.

Now, for users that reference an account, sign-in and every session and API
key are refused (object_identity.member_account, AccountUnusableError):
under enforcement the answer is 403 code account_unusable with a fixed
message (the detail only for the operator), otherwise the credential carries
no authority; sign-in is 403 account_unusable in both modes, and only after
the right password. Each refusal writes an account_unusable ops line (at
most one a minute per user, account, reason and method). An unreadable
accounts.tsv is 503 identity_store_unavailable at sign-in too. Nothing is
ended or deleted, so restoring the row restores everyone.

Users with no account (single-user installs, users made before accounts
existed: an empty account_id, or a users.tsv with no account_id column) never
read accounts.tsv and keep working whatever state it is in.
"""

import urllib.parse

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
    key_ids,
    login,
    new_key,
    seen,
    stored_session,
)
from test_object_server import raw_request

import object_credentials
import object_identity
import object_ops_log
import object_server


@pytest.fixture(autouse=True)
def fresh_log_throttle():
    object_server._ACCOUNT_UNUSABLE_LOGGED.clear()
    yield
    object_server._ACCOUNT_UNUSABLE_LOGGED.clear()


def accounts_file(data):
    return object_identity.accounts_path(data)


def drop_account_row(data, account_id="acme"):
    path = accounts_file(data)
    path.write_text("".join(line for line in path.read_text().splitlines(keepends=True)
                            if not line.startswith(f"{account_id}\t")))


def break_account_row(data, account_id="acme"):
    """A row whose created_at is not a timestamp: it does not parse."""
    path = accounts_file(data)
    lines = path.read_text().splitlines(keepends=True)
    out = []
    for line in lines:
        if line.startswith(f"{account_id}\t"):
            fields = line.split("\t")
            fields[4] = "not-a-date"
            line = "\t".join(fields)
        out.append(line)
    path.write_text("".join(out))


def password_login(user_id, password=PASSWORD):
    return call("POST", "/identity/session", {"user_id": user_id, "password": password})


def refused(token):
    """What a request with this credential gets when its account is unusable."""
    status, payload = call("GET", "/identity", token=token)
    if enforced():
        assert status == 403, payload
        assert payload == {
            "status": "error",
            "code": "account_unusable",
            "error": object_server.ACCOUNT_UNUSABLE_MESSAGE,
        }
    else:
        assert status == 200 and payload["subject"]["user_id"] is None, payload
    return True


def unusable_lines(data):
    return object_ops_log.read_events(base_dir=data, kind="auth", event="account_unusable")


def bob_signed_in():
    add_account("acme", ["pro"])
    add_user("bob", "acme")
    session, minted, key = login("bob"), admin_session("bob"), new_key("bob")
    assert seen(session) == ("bob", "acme", ["pro"]) and seen(key) == ("bob", "acme", [])
    return session, minted, key


# ---- the three broken shapes -------------------------------------------------

@pytest.mark.parametrize("breakage, reason", [
    (drop_account_row, "missing"),
    (lambda data: accounts_file(data).unlink(), "missing"),
    (break_account_row, "unparsed"),
])
def test_sessions_keys_and_sign_in_are_refused_and_restoring_the_row_restores_them(data, breakage, reason):
    session, minted, key = bob_signed_in()
    good = accounts_file(data).read_text()

    breakage(data)
    for token in (session, minted, key):
        assert refused(token)
        if enforced():
            assert not can_read(token, "notes")
    status, payload = password_login("bob")
    assert status == 403 and payload["code"] == "account_unusable", payload
    assert "acme" not in payload["error"]                    # no detail for the user

    lines = unusable_lines(data)
    assert lines, "every refusal leaves an ops line"
    assert {line["identifier"] for line in lines} == {"acme"}
    assert {line["user_id"] for line in lines} == {"bob"}
    assert {line["label"] for line in lines} == {f"reason={reason}"}
    assert {"session", "api_key", "password"} <= {line["auth_method"] for line in lines}

    # Nothing ended or deleted: the row coming back restores everyone.
    assert not stored_session(data, session).revoked_at and len(key_ids(data)) == 1
    accounts_file(data).write_text(good)
    for token in (session, minted):
        assert seen(token) == ("bob", "acme", ["pro"])
    assert seen(key) == ("bob", "acme", [])
    assert login("bob") is not None


def test_a_wrong_password_is_still_just_invalid_credentials(data):
    """The account's state is told only to someone who knows the password."""
    add_account("acme")
    add_user("bob", "acme")
    drop_account_row(data)
    status, payload = password_login("bob", "not-the-password")
    assert status == 401 and payload == {"status": "error", "error": "Invalid credentials"}
    assert unusable_lines(data) == []


def test_the_browser_login_form_says_so_instead_of_failing(data):
    add_account("acme")
    status, payload = call("POST", "/identity/users",
                           {"user_id": "bob", "account_id": "acme", "email": "bob@example.org"}, admin=True)
    assert status == 201, payload
    object_credentials.set_password("bob", PASSWORD, base_dir=data)
    drop_account_row(data)
    form = urllib.parse.urlencode({"email": "bob@example.org", "password": PASSWORD}).encode()
    status, headers, _ = raw_request("/login", method="POST", body=form,
                                     headers=[("content-type", "application/x-www-form-urlencoded")])
    assert status in (302, 303), status
    location = dict(headers)[b"location"].decode()
    assert location == "/login?error=account"
    assert b"set-cookie" not in dict(headers)
    status, _, page = raw_request("/login", query_string="error=account")
    assert status == 200
    assert b"can&#x27;t be used right now" in page or b"can't be used right now" in page


def test_the_admin_route_says_which_account_and_why(data):
    add_account("acme")
    add_user("bob", "acme")
    drop_account_row(data)
    status, payload = call("POST", "/identity/sessions", {"user_id": "bob"}, admin=True)
    assert status == 403 and payload["code"] == "account_unusable", payload
    assert "acme" in payload["error_detail"] and "no row" in payload["error_detail"]
    status, payload = call("POST", "/identity/users/bob/api-keys", {"name": "x"}, admin=True)
    assert status == 403 and payload["code"] == "account_unusable", payload
    assert key_ids(data) == []


def test_an_unreadable_accounts_file_is_503_at_sign_in_not_500(data):
    add_account("acme")
    add_user("bob", "acme")
    path = accounts_file(data)
    path.unlink()
    path.mkdir()
    status, payload = password_login("bob")
    assert status == 503 and payload["code"] == "identity_store_unavailable", payload


def test_repeated_refusals_log_once_a_minute(data):
    session, _, _ = bob_signed_in()
    drop_account_row(data)
    for _ in range(5):
        refused(session)
    assert len([line for line in unusable_lines(data) if line["auth_method"] == "session"]) == 1


# ---- who is not affected -----------------------------------------------------

def test_users_with_no_account_never_read_accounts_tsv(data):
    """A single-user install: no account anywhere, and accounts.tsv in any
    state at all (absent, unreadable) changes nothing for them."""
    add_user("nina")
    assert not accounts_file(data).exists()
    session, key = login("nina"), new_key("nina")
    assert seen(session) == ("nina", None, []) and seen(key) == ("nina", None, [])
    accounts_file(data).mkdir(parents=True)                  # unreadable as a file
    assert seen(session) == ("nina", None, []) and seen(key) == ("nina", None, [])
    assert login("nina") is not None
    assert unusable_lines(data) == []


def test_users_from_before_accounts_existed_keep_working(data):
    """A users.tsv written before the account_id and subscriptions columns."""
    path = object_identity.users_path(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    stamp = "2025-01-01T00:00:00Z"
    path.write_text(
        "user_id\temail\tdisplay_name\tstatus\troles\tcreated_at\tupdated_at\n"
        f"olga\tolga@example.org\tOlga\tactive\t[]\t{stamp}\t{stamp}\n"
    )
    object_credentials.set_password("olga", PASSWORD, base_dir=data)
    session = login("olga")
    assert session is not None
    key = new_key("olga")
    assert seen(session) == ("olga", None, []) and seen(key) == ("olga", None, [])
    assert unusable_lines(data) == []


def test_other_members_of_healthy_accounts_are_untouched(data):
    add_account("acme")
    add_account("globex", ["pro"])
    add_user("bob", "acme")
    add_user("gail", "globex")
    gail = login("gail")
    drop_account_row(data, "acme")
    assert seen(gail) == ("gail", "globex", ["pro"])
    assert login("gail") is not None


def test_an_ad_hoc_gateway_session_naming_an_unknown_account_still_works(data):
    """No user row: the gateway names accounts this box need not know."""
    status, payload = call("POST", "/identity/sessions",
                           {"user_id": "gateway-user", "account_id": "elsewhere"}, admin=True)
    assert status == 201, payload
    assert seen(payload["token"]) == ("gateway-user", "elsewhere", [])


def test_trusted_headers_cannot_assert_a_member_of_a_missing_account(data, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    add_account("acme")
    add_user("bob", "acme")
    status, payload = call("GET", "/identity", headers=[("x-dbbasic-user-id", "bob")])
    assert payload["subject"]["user_id"] == "bob"
    drop_account_row(data)
    status, payload = call("GET", "/identity", headers=[("x-dbbasic-user-id", "bob")])
    assert payload["subject"]["user_id"] is None and payload["auth"]["method"] == "anonymous"
    # An account id asserted for a user with no row here still refuses nothing.
    status, payload = call("GET", "/identity", headers=[("x-dbbasic-user-id", "visitor"),
                                                        ("x-dbbasic-account-id", "elsewhere")])
    assert payload["subject"]["user_id"] == "visitor"


# ---- the library ---------------------------------------------------------------

def test_the_library_refuses_by_default_and_explains_on_request(data):
    session, _, key = bob_signed_in()
    drop_account_row(data)
    assert object_identity.resolve_session_token(session, base_dir=data) is None
    with pytest.raises(object_identity.AccountUnusableError) as caught:
        object_identity.resolve_session_token(session, base_dir=data, raise_account_unusable=True)
    assert (caught.value.user_id, caught.value.account_id, caught.value.reason) == ("bob", "acme", "missing")
    import object_api_keys
    assert object_api_keys.resolve_api_key(key, base_dir=data) is None
    with pytest.raises(object_identity.AccountUnusableError):
        object_api_keys.resolve_api_key(key, base_dir=data, raise_account_unusable=True)
    with pytest.raises(object_identity.AccountUnusableError):
        object_identity.create_session({"user_id": "bob"}, base_dir=data)


# ---- a user with rows that disagree about the account --------------------------

def duplicate_user_row(data, user_id, account_id):
    """Append a second users.tsv row for the user, naming another account ("" for none)."""
    path = object_identity.users_path(data)
    lines = path.read_text().splitlines()
    header = lines[0].split("\t")
    [row] = [line for line in lines[1:] if line.split("\t")[0] == user_id]
    fields = row.split("\t")
    fields[header.index("account_id")] = account_id
    path.write_text("\n".join(lines + ["\t".join(fields)]) + "\n")


@pytest.mark.parametrize("other", ["globex", ""])
def test_rows_naming_different_accounts_are_refused_not_read_as_no_account(data, other):
    """Two rows for bob, one in acme and one in globex (disabled) or in none: the
    merged row used to name no account, which skipped every account check."""
    add_account("globex")
    call("PUT", "/identity/accounts/globex/status", {"status": "disabled"}, admin=True)
    session, minted, key = bob_signed_in()
    duplicate_user_row(data, "bob", other)

    for token in (session, minted, key):
        assert refused(token)
    status, payload = password_login("bob")
    assert status == 403 and payload["code"] == "account_unusable", payload
    status, payload = call("POST", "/identity/sessions", {"user_id": "bob"}, admin=True)
    assert status == 403 and "different accounts" in payload["error_detail"], payload

    named = "acme,globex" if other else "(none),acme"
    lines = unusable_lines(data)
    assert {line["identifier"] for line in lines} == {named}
    assert {line["label"] for line in lines} == {"reason=conflicting"}
    assert {"session", "api_key", "password"} <= {line["auth_method"] for line in lines}
    with pytest.raises(object_identity.AccountUnusableError) as caught:
        object_identity.resolve_session_token(session, base_dir=data, raise_account_unusable=True)
    assert caught.value.reason == "conflicting"


def test_trusted_headers_cannot_assert_a_user_whose_rows_disagree(data, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    add_account("acme")
    add_account("globex")
    add_user("bob", "acme")
    duplicate_user_row(data, "bob", "globex")
    status, payload = call("GET", "/identity", headers=[("x-dbbasic-user-id", "bob")])
    assert payload["subject"]["user_id"] is None and payload["auth"]["method"] == "anonymous"


def test_duplicate_rows_that_agree_are_unaffected(data):
    session, _, key = bob_signed_in()
    duplicate_user_row(data, "bob", "acme")
    assert seen(session) == ("bob", "acme", ["pro"]) and seen(key) == ("bob", "acme", [])
    add_user("nina")
    nina = login("nina")
    duplicate_user_row(data, "nina", "")
    assert seen(nina) == ("nina", None, [])
    assert login("nina") is not None
    assert unusable_lines(data) == []
