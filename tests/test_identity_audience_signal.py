"""An identity upstream that answers without this server's audience leaves a sign.

The refusal itself is old and unchanged (everyone it vouches for arrives as
anonymous). What was missing was any trace: no ops-log row, no /admin/status
alert, so a cutover against an upstream that had not been updated looked like
"everyone is logged out" with nothing pointing at the cause.
"""

from __future__ import annotations

import json

import pytest

import object_identity_sources
import object_server
from tests.test_identity_sources import AUDIENCE, box, stub, tok  # noqa: F401
from tests.test_object_server import auth_headers, request

EVENT = object_server.IDENTITY_AUDIENCE_OPS_EVENT


@pytest.fixture(autouse=True)
def fresh_throttle(monkeypatch):
    monkeypatch.setattr(object_server, "_IDENTITY_AUDIENCE_LOGGED", {})


def _rows():
    status, _, payload = request(
        "/admin/ops", query_string=f"kind=auth&event={EVENT}", headers=auth_headers()
    )
    assert status == 200, payload
    return [row for row in payload["events"] if row.get("event") == EVENT]


def _alerts():
    status, _, payload = request("/admin/status", headers=auth_headers())
    assert status == 200, payload
    return [a for a in payload["alerts"] if "identity upstream" in a]


def _anonymous(token="tok-user-1"):
    _, _, payload = request("/identity", headers=tok(token))
    return payload["subject"]["user_id"] is None


def test_an_answer_without_the_audience_key_is_a_row_and_an_alert(box, stub):
    stub.audience = None
    assert _anonymous()  # the refusal is unchanged
    [row] = _rows()
    assert row["auth_method"] == "identity_source:http_verify"
    assert row["label"] == "reason=audience_missing refused=1"
    assert not row.get("user_id") and not row.get("identifier")
    [alert] = _alerts()
    assert 'without the "audience" key' in alert
    assert "sign-ins through it are refused" in alert
    assert "DBBASIC_IDENTITY_AUDIENCE" in alert and "X-DBBASIC-Audience" in alert
    # Nothing of the token, the user, the URL or the audience value.
    dumped = json.dumps([row, alert])
    for secret in ("tok-user-1", "alice", stub.url, "127.0.0.1", AUDIENCE):
        assert secret not in dumped


@pytest.mark.parametrize("wrong", ["other-box.example", "", ["box-test.example"], 7])
def test_an_answer_with_another_audience_is_a_mismatch_row_and_alert(box, stub, wrong):
    stub.audience = wrong
    assert _anonymous()
    [row] = _rows()
    assert row["label"] == "reason=audience_mismatch refused=1"
    [alert] = _alerts()
    assert "that is not this server's name" in alert
    assert "other-box.example" not in json.dumps([row, alert])


def test_the_right_audience_leaves_no_row_and_no_alert(box, stub):
    assert not _anonymous()
    # A token the upstream does not know (401) is not an audience problem.
    assert _anonymous("tok-nobody")
    assert _rows() == []
    assert _alerts() == []


def test_the_alert_clears_once_the_upstream_names_this_server(box, stub):
    stub.audience = None
    assert _anonymous()
    assert _alerts()
    stub.audience = AUDIENCE
    assert not _anonymous("tok-user-2")
    assert _alerts() == []


def test_the_alert_ends_when_the_refusals_are_old(box, stub, monkeypatch):
    stub.audience = None
    assert _anonymous()
    assert _alerts()
    monkeypatch.setattr(object_server, "IDENTITY_AUDIENCE_ALERT_SECONDS", 0.0)
    assert _alerts() == []


def test_one_row_a_minute_per_reason(box, stub, monkeypatch):
    stub.audience = None
    for token in ("tok-user-1", "tok-user-2", "tok-staff"):
        assert _anonymous(token)
    assert stub.calls == 3
    assert [row["label"] for row in _rows()] == ["reason=audience_missing refused=1"]

    # The other reason has its own minute.
    stub.audience = "other-box.example"
    assert _anonymous("tok-bool")
    assert _anonymous("tok-not-numeric")
    assert sorted(row["label"] for row in _rows()) == [
        "reason=audience_mismatch refused=1",
        "reason=audience_missing refused=1",
    ]

    # A minute later the next refusal is a row again, and the refusals the
    # limit skipped are counted in a row of their own reason.
    logged = object_server._IDENTITY_AUDIENCE_LOGGED
    for key, (at, count) in list(logged.items()):
        logged[key] = (at - object_server.IDENTITY_AUDIENCE_OPS_SECONDS - 1, count)
    object_identity_sources.forget()
    assert _anonymous("tok-user-1")
    labels = sorted(row["label"] for row in _rows())
    assert labels == [
        "reason=audience_mismatch refused=1",
        "reason=audience_mismatch refused=2",
        "reason=audience_missing refused=1",
        "reason=audience_missing refused=2",
    ]


@pytest.mark.parametrize("mode", ["html_type", "not_json", "a_list"])
def test_a_200_that_is_not_a_json_object_is_a_not_json_row_and_alert(box, stub, monkeypatch, mode):
    """An upstream that redirects to its login page answers 200 HTML."""
    if mode == "a_list":
        # A JSON list where an object belongs.
        source = object_identity_sources.configured_sources()[0]
        monkeypatch.setattr(
            source, "fetch", lambda *args: (200, b'[{"user_id": 1}]', "application/json")
        )
    else:
        stub.mode = mode
    assert _anonymous()  # the refusal is unchanged
    [row] = _rows()
    assert row["label"] == "reason=not_json refused=1"
    assert row["auth_method"] == "identity_source:http_verify"
    [alert] = _alerts()
    assert "something that is not a JSON object" in alert
    assert "sign-ins through it are refused" in alert
    dumped = json.dumps([row, alert])
    for secret in ("tok-user-1", "hello", stub.url, "127.0.0.1", AUDIENCE):
        assert secret not in dumped


def test_not_json_has_its_own_minute_and_clears_with_a_good_answer(box, stub):
    stub.mode = "not_json"
    assert _anonymous("tok-user-1")
    assert _anonymous("tok-user-2")
    stub.mode = "ok"
    stub.audience = None
    assert _anonymous("tok-staff")
    assert sorted(row["label"] for row in _rows()) == [
        "reason=audience_missing refused=1",
        "reason=not_json refused=1",
    ]
    [alert] = _alerts()
    assert "not a JSON object" in alert and 'without the "audience" key' in alert
    stub.audience = AUDIENCE
    object_identity_sources.forget()
    assert not _anonymous("tok-user-2")
    assert _alerts() == []


# --- an upstream that refuses this server itself (HTTP 403) -----------------
#
# An upstream that checks X-DBBASIC-Verify-Secret and X-DBBASIC-Audience
# answers 403 to a request that fails either, whatever the token. That is
# not one user's bad token: it refuses everyone, so it gets the same row and
# alert. A 401 is one token the upstream does not know and stays silent.

UPSTREAM_SECRET = "made-up-upstream-secret-0123456789"
WRONG_SECRET = "made-up-wrong-secret-9876543210ab"


def _secret_here(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, raising=False)
    else:
        monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, value)
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)


@pytest.mark.parametrize("here", [WRONG_SECRET, None])
def test_an_upstream_refusing_this_server_is_a_row_and_an_alert(box, stub, monkeypatch, here):
    stub.expect_secret = UPSTREAM_SECRET
    _secret_here(monkeypatch, here)
    assert _anonymous()  # the refusal is unchanged
    status, _, _ = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 401  # as before: a token nobody vouched for
    assert stub.calls == 1  # the refusal is cached as before
    [row] = _rows()
    assert row["auth_method"] == "identity_source:http_verify"
    assert row["label"] == "reason=upstream_forbidden refused=1"
    assert not row.get("user_id") and not row.get("identifier")
    [alert] = _alerts()
    assert "refusing this server's verify requests (HTTP 403)" in alert
    assert "every sign-in through it is refused" in alert
    assert "DBBASIC_IDENTITY_VERIFY_SECRET" in alert
    assert "DBBASIC_IDENTITY_AUDIENCE" in alert
    assert "audience\" key" not in alert  # not an audience-echo problem
    dumped = json.dumps([row, alert])
    for secret in (UPSTREAM_SECRET, WRONG_SECRET, "tok-user-1", "alice", stub.url,
                   "127.0.0.1", AUDIENCE):
        assert secret not in dumped


def test_a_401_is_one_bad_token_and_leaves_no_row_and_no_alert(box, stub, monkeypatch):
    stub.expect_secret = UPSTREAM_SECRET
    _secret_here(monkeypatch, UPSTREAM_SECRET)
    assert not _anonymous()
    for token in ("tok-nobody", "tok-unknown", "tok-nope"):
        assert _anonymous(token)
    assert _rows() == []
    assert _alerts() == []


def test_the_forbidden_alert_clears_once_the_upstream_accepts_this_server(box, stub, monkeypatch):
    stub.expect_secret = UPSTREAM_SECRET
    _secret_here(monkeypatch, WRONG_SECRET)
    assert _anonymous()
    assert _alerts()
    stub.expect_secret = WRONG_SECRET  # the upstream's secret is corrected
    object_identity_sources.forget()
    assert not _anonymous("tok-user-2")
    assert _alerts() == []


def test_one_forbidden_row_a_minute(box, stub, monkeypatch):
    stub.expect_secret = UPSTREAM_SECRET
    _secret_here(monkeypatch, WRONG_SECRET)
    for token in ("tok-user-1", "tok-user-2", "tok-staff"):
        assert _anonymous(token)
    assert stub.calls == 3
    assert [row["label"] for row in _rows()] == ["reason=upstream_forbidden refused=1"]

    logged = object_server._IDENTITY_AUDIENCE_LOGGED
    for key, (at, count) in list(logged.items()):
        logged[key] = (at - object_server.IDENTITY_AUDIENCE_OPS_SECONDS - 1, count)
    object_identity_sources.forget()
    assert _anonymous("tok-user-1")
    assert sorted(row["label"] for row in _rows()) == [
        "reason=upstream_forbidden refused=1",
        "reason=upstream_forbidden refused=3",
    ]


def test_forbidden_and_audience_missing_are_both_named(box, stub):
    stub.audience = None
    assert _anonymous("tok-user-1")
    stub.expect_secret = UPSTREAM_SECRET  # this box sends none: 403
    assert _anonymous("tok-user-2")
    assert sorted(row["label"] for row in _rows()) == [
        "reason=audience_missing refused=1",
        "reason=upstream_forbidden refused=1",
    ]
    [alert] = _alerts()
    assert "(HTTP 403)" in alert and "DBBASIC_IDENTITY_VERIFY_SECRET" in alert
    assert 'without the "audience" key' in alert
    assert UPSTREAM_SECRET not in alert


# --- an upstream that is down (503 for users) -------------------------------
#
# The newest problem wins: an outage must not hide behind an older 403 alert,
# and a 403 after an outage replaces the outage. The first 200 clears all.


def _503(token="tok-user-1"):
    status, _, _ = request("/identity", headers=tok(token))
    return status == 503


@pytest.mark.parametrize("mode", ["down", "redirect"])
def test_an_unavailable_upstream_is_a_row_and_an_alert(box, stub, mode):
    stub.mode = mode
    assert _503()
    [row] = _rows()
    assert row["label"] == "reason=upstream_unavailable refused=1"
    [alert] = _alerts()
    assert "unreachable, timing out or answering with an error" in alert
    assert "503" in alert and "(HTTP 403)" not in alert
    dumped = json.dumps([row, alert])
    for secret in ("tok-user-1", "alice", stub.url, "127.0.0.1", AUDIENCE):
        assert secret not in dumped
    stub.mode = "ok"
    assert not _anonymous("tok-user-2")
    assert _alerts() == []


def test_an_outage_replaces_a_stale_403_alert_and_a_403_replaces_the_outage(
    box, stub, monkeypatch
):
    stub.expect_secret = UPSTREAM_SECRET
    _secret_here(monkeypatch, WRONG_SECRET)
    assert _anonymous()
    [alert] = _alerts()
    assert "(HTTP 403)" in alert
    stub.expect_secret = None
    stub.mode = "down"
    assert _503("tok-user-2")
    [alert] = _alerts()
    assert "unreachable" in alert and "(HTTP 403)" not in alert
    stub.mode = "ok"
    stub.expect_secret = UPSTREAM_SECRET
    assert _anonymous("tok-staff")
    [alert] = _alerts()
    assert "(HTTP 403)" in alert and "unreachable" not in alert
