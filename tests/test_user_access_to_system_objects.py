"""What user code may call, and what a customer's GET /objects shows.

Two design questions from the sandbox simulation, answered with reversible
(closed) defaults: user code may only call system/package objects that opt in
with ``USER_CALLABLE = True``, and a non-admin's object list shows their own
objects plus system objects that say ``LISTED = True``. Admins see everything.
"""
from __future__ import annotations

import pytest

import object_sandbox
import object_user_access as access
from runtime_modes import MODES, configure, run_object, write_object
from test_object_server import (
    create_identity_session,
    enable_admin_token,
    auth_headers,
    request,
    session_headers,
)

PING = "def GET(request):\n    return {'pong': True}\n"
CALLER = """
def GET(request):
    return _runtime.load_object("tools_target").execute("GET", {})
"""


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    object_sandbox.shutdown()


# -- the flag reader ------------------------------------------------------------


def test_flags_are_read_statically_and_only_literal_true_counts(tmp_path):
    src = tmp_path / "x.py"
    src.write_text("USER_CALLABLE = True\nLISTED = 'yes'\nraise SystemExit('never executed')\n")
    assert access.declared_flags(src) == {"USER_CALLABLE"}
    src.write_text("LISTED: bool = True\nUSER_CALLABLE = True\nUSER_CALLABLE = False\n")
    assert access.declared_flags(src) == {"LISTED"}  # mtime/size changed: re-read
    src.write_text("def broken(:\n")
    assert access.declared_flags(src) == frozenset()


# -- _runtime.load_object ---------------------------------------------------------


@pytest.mark.parametrize("mode", MODES)
def test_user_code_cannot_call_a_system_object_that_has_not_opted_in(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_target", PING)
    write_object(root, "u_7_main", CALLER)
    result = run_object(mode, root, "u_7_main")
    assert not result.ok
    assert "USER_CALLABLE" in result.error.message and "tools_target" in result.error.message


@pytest.mark.parametrize("mode", MODES)
def test_user_code_can_call_a_system_object_that_opted_in(mode, monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_target", "USER_CALLABLE = True\n" + PING)
    write_object(root, "u_7_main", CALLER)
    result = run_object(mode, root, "u_7_main")
    assert result.ok, result.error
    assert result.result == {"pong": True}


def test_a_system_object_may_still_call_a_system_object_freely(monkeypatch, tmp_path):
    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_target", PING)
    write_object(root, "tools_main", CALLER)
    assert run_object("in_process", root, "tools_main").result == {"pong": True}


def test_the_refusal_reaches_the_daemon_path_too(monkeypatch, tmp_path):
    """A user object run by the daemon (a scheduled method) goes through the
    same sandbox proxy, so the same rule applies."""
    import json

    import object_daemon
    import object_state
    from python_object_runtime import PythonObjectRuntime

    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    data_dir, root = configure(monkeypatch, tmp_path)
    (root / "triggers").mkdir(parents=True, exist_ok=True)
    (root / "triggers" / "scheduler.py").write_text("def POST(request):\n    return {}\n")
    write_object(root, "tools_target", PING)
    write_object(root, "u_7_job", CALLER.replace("def GET(request):", "def work():") + (
        "\ndef GET(request):\n    return _schedule(60, 'work')\n"))
    assert run_object("in_process", root, "u_7_job").ok
    manager = object_state.ObjectStateManager("scheduler", base_dir=data_dir)
    key = "task_obj.u_7_job.work"
    row = json.loads(manager.get(key))
    row["next_run"] = 1
    manager.set(key, json.dumps(row))
    object_daemon.process_scheduler(PythonObjectRuntime())
    manager.reload()
    assert "USER_CALLABLE" in json.loads(manager.get(key))["last_error"]


# -- GET /objects -----------------------------------------------------------------


@pytest.fixture
def listing_box(tmp_path, monkeypatch):
    _, root = configure(monkeypatch, tmp_path)
    enable_admin_token(monkeypatch)
    write_object(root, "tools_internal", PING)
    write_object(root, "tools_public", "LISTED = True\n" + PING)
    write_object(root, "u_1_mine", PING)
    write_object(root, "u_2_theirs", PING)
    token, _ = create_identity_session({"user_id": "1"})
    return session_headers(token)


def ids(headers):
    status, _, payload = request("/objects", query_string="format=json", headers=headers)
    assert status == 200
    return {obj["object_id"] for obj in payload["objects"]}


def test_a_customer_sees_their_own_and_listed_system_objects_only(listing_box):
    assert ids(listing_box) == {"u_1_mine", "tools_public"}


def test_the_admin_sees_everything(listing_box):
    assert ids(auth_headers()) >= {"tools_internal", "tools_public", "u_1_mine", "u_2_theirs"}


def test_listing_is_discovery_only_an_unlisted_object_is_still_governed_by_permissions(listing_box):
    """Unlisted does not mean forbidden or hidden-by-404: this flag changes
    what is listed, nothing about who may run it."""
    status, _, _ = request("/objects/tools_internal", headers=listing_box)
    assert status == request("/objects/tools_public", headers=listing_box)[0]
