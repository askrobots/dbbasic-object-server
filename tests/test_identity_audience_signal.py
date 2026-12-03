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
