"""A configured identity source counts as a user sign-in path for enforcement.

Users who sign in only through an external verifier (DBBASIC_IDENTITY_VERIFY_URL)
have no local users, sessions or API keys. The readiness check used to call
that "No non-admin identity path". A verify URL that is set but invalid does
not count, and nothing here contacts the verifier.
"""
from __future__ import annotations

import pytest

import object_identity_sources
import object_server
from test_object_server import request, save_permission_policy

TOKEN = "t" * 32
NO_PATH = (
    "No non-admin identity path is available; enable trusted headers, "
    "guarded session login, password login, or create an active session "
    "before enforcement."
)
VERIFY = object_identity_sources.IDENTITY_VERIFY_URL_ENV


@pytest.fixture
def enforced(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    for name in (
        object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV,
        object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV,
        object_server.PERMISSION_TRUST_HEADERS_ENV,
        object_server.SESSION_LOGIN_ENV,
        object_server.PASSWORD_LOGIN_ENV,
        VERIFY,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, "test-shared-secret-0123")
    monkeypatch.setenv(object_identity_sources.IDENTITY_AUDIENCE_ENV, "box-test.example")
    save_permission_policy(
        data_dir,
        {
            "access_mode": "registered",
            "rules": [
                {"effect": "allow", "principal": "authenticated", "actions": ["read"],
                 "collection": "contacts"}
            ],
        },
    )
    return data_dir


def _blockers():
    """Readiness blockers: advisory now (enforcement stays on); see test_enforcement_fail_closed."""
    return object_server.object_permission_status.enforcement_readiness(
        base_dir=object_server._data_dir(), permissions=object_server._permission_readiness_inputs()
    )["blockers"]


def _problems():
    return object_server._permission_enforcement_problems()


def test_without_an_identity_source_the_old_blocker_stands_as_a_problem(enforced):
    assert _blockers() == [NO_PATH]
    assert _problems() == [object_server.object_permission_status.NO_SIGN_IN_PATH_PROBLEM]
    # a problem is reported, never acted on by opening
    assert object_server._permission_enforcement_enabled() is True
    assert object_server._permission_enforcement_blocked() is False


def test_identity_source_counts_as_a_sign_in_path(enforced, monkeypatch):
    monkeypatch.setenv(VERIFY, "https://auth.example.com/verify/")
    assert _blockers() == []
    assert _problems() == []
    assert object_server._permission_enforcement_problem() is None


@pytest.mark.parametrize(
    "bad",
    ["ftp://auth.example.com/verify/", "auth.example.com/verify", "   ",
     "http://auth.example.com/verify/"],
)
def test_invalid_verify_url_does_not_count(enforced, monkeypatch, bad):
    monkeypatch.setenv(VERIFY, bad)
    assert _blockers() == [NO_PATH]
    assert _problems() == [object_server.object_permission_status.NO_SIGN_IN_PATH_PROBLEM]


def test_status_lists_the_identity_source_and_drops_the_no_sessions_warning(enforced, monkeypatch):
    headers = [("authorization", f"Token {TOKEN}")]
    _, _, before = request("/permissions/status", headers=headers)
    assert before["permissions"]["identity_source_configured"] is False
    assert any("no active DBBASIC sessions" in w for w in before["warnings"])
    monkeypatch.setenv(VERIFY, "https://auth.example.com/verify/")
    _, _, after = request("/permissions/status", headers=headers)
    assert after["permissions"]["identity_source_configured"] is True
    assert after["readiness"] == {"can_enable_enforcement": True, "blockers": []}
    assert not any("no active DBBASIC sessions" in w for w in after["warnings"])


def test_a_remote_source_without_its_secret_or_audience_does_not_count(enforced, monkeypatch):
    monkeypatch.setenv(VERIFY, "https://auth.example.com/verify/")
    monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV)
    assert _blockers() == [NO_PATH]
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, "test-shared-secret-0123")
    monkeypatch.delenv(object_identity_sources.IDENTITY_AUDIENCE_ENV)
    assert _blockers() == [NO_PATH]
