"""What a box says at startup when enforcement is requested and something is wrong.

DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true used to be a request that a
readiness gate could decline: with no admin token, no usable policy or no
sign-in path, every request ran unenforced (shadow mode) while the operator
believed customers were fenced. So the server refused to start in that
state unless DBBASIC_ALLOW_START_WITH_BLOCKED_ENFORCEMENT=true, which
started it open.

Requested enforcement is now always effective. The one refusal left is a
missing admin token, because the token is the way in for every other
problem. The override now starts the box ENFORCED without a token, and says
so. Other problems start the box enforced with a WARNING, and /admin/status
leads with an alert that says enforcement is ON and what the problem does.
"""
from __future__ import annotations

import asyncio
import logging

import pytest

import object_server
from test_object_server import request

TOKEN = "t" * 32


def run_lifespan():
    sent = []
    inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive():
        return inbox.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(object_server._handle_lifespan(receive, send))
    return sent


@pytest.fixture
def no_token(tmp_path, monkeypatch):
    """Enforcement requested, no admin token and no policy."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.delenv("DBBASIC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.delenv(object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV, raising=False)
    monkeypatch.delenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, raising=False)
    return tmp_path


def test_enforcement_without_an_admin_token_refuses_to_start_and_logs_an_error(no_token, caplog, capsys):
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.failed"
    message = sent[0]["message"]
    assert message.startswith("Refusing to start:")
    assert object_server.ADMIN_TOKEN_ENV in message and "Set it and start again" in message
    assert "UNENFORCED" not in message and "BLOCKED" not in message
    assert any(r.levelno == logging.ERROR and "Refusing to start" in r.getMessage() for r in caplog.records)
    assert "ERROR" in capsys.readouterr().err


def test_a_failing_diagnostic_does_not_skip_the_missing_token_refusal(no_token, monkeypatch):
    """The diagnostics are wrapped so they cannot take the box down; the token check
    sat inside that wrapper, so an unexpected error started an enforced box with no
    way in over HTTP."""
    def boom():
        raise RuntimeError("diagnostic bug")

    monkeypatch.setattr(object_server, "_permission_enforcement_problems", boom)
    sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.failed"
    assert object_server.ADMIN_TOKEN_ENV in sent[0]["message"]


def test_override_starts_enforced_without_an_admin_token_and_says_so(no_token, monkeypatch, caplog, capsys):
    monkeypatch.setenv(object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV, "true")
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.complete"
    err = capsys.readouterr().err
    assert "starting ENFORCED without DBBASIC_ADMIN_TOKEN" in err
    assert "no longer runs requests unenforced" in err
    assert f"{object_server.PERMISSION_ENFORCEMENT_ENV}=false" in err  # the way to go unenforced on purpose
    assert "goes away in a later release" in err
    assert object_server._permission_enforcement_enabled() is True
    assert object_server._permission_mode() == "enforced"
    # enforced: an anonymous caller gets the default (deny-all) policy, not the data
    status, _, payload = request("/collections/anything/records")
    assert status in (401, 403, 404), payload


def test_enforcement_not_requested_starts_quietly(no_token, monkeypatch, caplog):
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV)
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.complete"
    assert not caplog.records


def test_admin_status_alert_says_enforced_and_names_the_problem(no_token, monkeypatch):
    # An admin token but no sign-in path: enforced, only the admin token and
    # public grants get in. That is a problem worth an alert, not an open box.
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    status, _, payload = request("/admin/status", headers=[("authorization", f"Token {TOKEN}")])
    assert status == 200
    perm = payload["capabilities"]["permission_enforcement"]
    assert perm["blocked"] is False and perm["enabled"] is True and perm["mode"] == "enforced"
    assert perm["problems"] and perm["blockers"] == perm["problems"] and perm["fix"]
    alert = payload["alerts"][0]
    assert alert.startswith("Permission enforcement is ON")
    assert "No non-admin sign-in path" in alert
    assert "NOT being enforced" not in alert and "BLOCKED" not in alert


def test_problems_name_the_missing_admin_token(no_token):
    problems = object_server._permission_enforcement_problems()
    assert any(p.startswith("No admin token") for p in problems)


def test_allow_unready_is_a_noop_and_says_so_at_start(no_token, monkeypatch, capsys):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    assert run_lifespan()[0]["type"] == "lifespan.startup.complete"
    assert "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT is no longer needed" in capsys.readouterr().err
    status, _, payload = request("/permissions/status", headers=[("authorization", f"Token {TOKEN}")])
    assert status == 200
    assert payload["permissions"]["allow_unready_enforcement"] is True  # kept one release
    assert any("no longer does anything" in w for w in payload["warnings"])


def test_healthy_server_has_no_alerts_and_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV, raising=False)
    status, _, payload = request("/admin/status", headers=[("authorization", f"Token {TOKEN}")])
    assert status == 200 and payload["alerts"] == []
    assert run_lifespan()[0]["type"] == "lifespan.startup.complete"


# --- DBBASIC_REQUIRE_PERMISSION_ENFORCEMENT -----------------------------------
# A hosted, multi-user box must never come up with enforcement off. The flag
# is opt-in: unset, a box with enforcement off or in audit starts as before.

@pytest.fixture
def requirable(no_token, monkeypatch):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV)
    monkeypatch.delenv(object_server.PERMISSION_AUDIT_ENV, raising=False)
    monkeypatch.delenv(object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV, raising=False)
    return no_token


@pytest.mark.parametrize("mode", ["off", "audit"])
def test_required_enforcement_refuses_to_start_unless_enforced(requirable, monkeypatch, caplog,
                                                               capsys, mode):
    if mode == "audit":
        monkeypatch.setenv(object_server.PERMISSION_AUDIT_ENV, "true")
    monkeypatch.setenv(object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV, "1")
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.failed"
    message = sent[0]["message"]
    assert message.startswith("Refusing to start:") and "\n" not in message
    assert object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV in message
    assert f"enforcement is {mode}" in message
    assert f"{object_server.PERMISSION_ENFORCEMENT_ENV}=true" in message
    assert any("Refusing to start" in r.getMessage() for r in caplog.records)
    assert "ERROR" in capsys.readouterr().err


def test_required_enforcement_refuses_an_enforcement_flag_that_is_not_true(requirable, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "ture")
    monkeypatch.setenv(object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV, "true")
    assert run_lifespan()[0]["type"] == "lifespan.startup.failed"


def test_required_enforcement_starts_when_enforced(requirable, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV, "true")
    assert run_lifespan()[0]["type"] == "lifespan.startup.complete"


@pytest.mark.parametrize("required", [None, "false", "0"])
@pytest.mark.parametrize("mode", ["off", "audit"])
def test_without_the_requirement_off_and_audit_start_as_before(requirable, monkeypatch,
                                                               required, mode):
    if mode == "audit":
        monkeypatch.setenv(object_server.PERMISSION_AUDIT_ENV, "true")
    if required is not None:
        monkeypatch.setenv(object_server.REQUIRE_PERMISSION_ENFORCEMENT_ENV, required)
    assert run_lifespan()[0]["type"] == "lifespan.startup.complete"
