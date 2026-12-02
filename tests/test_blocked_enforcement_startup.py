"""Asking for permission enforcement and silently not getting it.

DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true without a usable policy (or admin
token) leaves enforcement blocked: every request runs unenforced while the
operator believes customers are fenced to their own data. It used to show only
in /identity. Now the server logs an ERROR naming the reason and the fix,
refuses to start unless DBBASIC_ALLOW_START_WITH_BLOCKED_ENFORCEMENT=true, and
/admin/status leads with it.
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
def blocked(tmp_path, monkeypatch):
    """Enforcement requested, no admin token and no policy: blocked."""
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.delenv("DBBASIC_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.delenv(object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV, raising=False)
    monkeypatch.delenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, raising=False)
    return tmp_path


def test_blocked_enforcement_refuses_to_start_and_logs_an_error(blocked, caplog, capsys):
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.failed"
    message = sent[0]["message"]
    assert "BLOCKED" in message and "Admin recovery token" in message
    assert object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV in message  # the fix is named
    assert any(r.levelno == logging.ERROR and "BLOCKED" in r.getMessage() for r in caplog.records)
    assert "ERROR" in capsys.readouterr().err


def test_override_starts_anyway_but_still_logs_the_error(blocked, monkeypatch, caplog):
    monkeypatch.setenv(object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV, "true")
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.complete"
    assert any("BLOCKED" in r.getMessage() for r in caplog.records)


def test_enforcement_not_requested_starts_quietly(blocked, monkeypatch, caplog):
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV)
    with caplog.at_level(logging.ERROR):
        sent = run_lifespan()
    assert sent[0]["type"] == "lifespan.startup.complete"
    assert not caplog.records


def test_admin_status_leads_with_the_blocked_enforcement(blocked, monkeypatch):
    # An admin token alone does not unblock: no sign-in path is configured
    # (an empty policy alone would not block; it is enforced as deny-all, see
    # test_fresh_box_enforcement), so the blockers differ but the alert must be there.
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    status, _, payload = request("/admin/status", headers=[("authorization", f"Token {TOKEN}")])
    assert status == 200
    perm = payload["capabilities"]["permission_enforcement"]
    assert perm["blocked"] is True
    assert payload["alerts"] and "BLOCKED" in payload["alerts"][0]
    assert perm["blockers"] and perm["fix"]


def test_admin_status_alerts_when_the_admin_token_is_missing_reason_named(blocked):
    reasons = object_server._permission_enforcement_block_reasons()
    assert any("Admin recovery token" in r for r in reasons)


def test_healthy_server_has_no_alerts_and_starts(tmp_path, monkeypatch):
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TOKEN)
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV, raising=False)
    status, _, payload = request("/admin/status", headers=[("authorization", f"Token {TOKEN}")])
    assert status == 200 and payload["alerts"] == []
    assert run_lifespan()[0]["type"] == "lifespan.startup.complete"
