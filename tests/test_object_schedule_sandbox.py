"""``_schedule`` for user objects (``u_<uid>_*``), through the sandbox proxy.

A user object may keep itself fresh like any other, but the schedule is a
standing order for the daemon to run code, so it is bounded: an object may
schedule only itself, no faster than once a minute, and one user's objects
hold at most a fixed number of schedules. Each limit missing is one user
filling the daemon's every poll.

As in test_object_sandbox.py, the plumbing runs everywhere under
``unsafe-dev`` and the same checks run behind the real wall on Linux with
Landlock ABI >= 6 (skipped elsewhere; run in Linux Docker).
"""
from __future__ import annotations

import json
import os
import textwrap

import pytest

import object_daemon
import object_sandbox
import object_schedule
import object_state
from python_object_runtime import PythonObjectRuntime
from runtime_modes import configure, run_object, write_object

HAS_WALL = (
    object_sandbox.landlock_abi() >= object_sandbox.MIN_LANDLOCK_ABI
    and hasattr(os, "geteuid")
    and os.geteuid() != 0
    and object_sandbox.launcher_info() is not None
)
WALL_REASON = ("needs Linux with Landlock ABI >= 4, a non-root user and the root sandbox launcher; "
               "run in Linux Docker (see test_object_sandbox.py)")

ISOLATION = [
    pytest.param(object_sandbox.UNSAFE_DEV, id="unsafe-dev"),
    pytest.param("", id="walled", marks=pytest.mark.skipif(not HAS_WALL, reason=WALL_REASON)),
]

USER_TICKER = textwrap.dedent('''
    def tick():
        _state_manager.increment("ticks")
        return {"ticks": _state_manager.get("ticks")}

    def GET(request):
        try:
            return {"task": _schedule(request.get("every", 60), request.get("method", "tick"))}
        except Exception as exc:
            return {"refused": type(exc).__name__ + ": " + str(exc)}

    def DELETE(request):
        return {"removed": _unschedule()}
''')

# Reaches past _schedule to the raw proxy and names handle 1 -- an object
# it loaded -- the way a hostile object would try to schedule someone else.
CROSS_OBJECT = textwrap.dedent('''
    def GET(request):
        _runtime.load_object("u_1_ticker")
        channel = object.__getattribute__(_state_manager, "_channel")
        remote = type(_state_manager).__mro__[1]
        try:
            remote(channel, "schedule", 1)._call("schedule", 60, "tick")
        except Exception as exc:
            return {"refused": type(exc).__name__ + ": " + str(exc)}
        return {"refused": None}
''')


@pytest.fixture(autouse=True)
def _kill_spares():
    yield
    object_sandbox.shutdown()


@pytest.fixture(params=ISOLATION)
def isolation(request, monkeypatch):
    if request.param:
        monkeypatch.setenv(object_sandbox.ISOLATION_ENV, request.param)
    else:
        monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    return request.param


def tasks(data_dir):
    state = object_state.get_object_state("scheduler", data_dir)
    return {key: json.loads(value) for key, value in state.items() if key.startswith("task_")}


def test_user_object_schedules_itself(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_1_ticker", USER_TICKER)

    result = run_object("in_process", root, "u_1_ticker", "GET", {"every": 60})

    assert result.ok, result.error
    assert result.result["task"]["id"] == "obj.u_1_ticker.tick"
    assert list(tasks(data_dir)) == ["task_obj.u_1_ticker.tick"]
    assert run_object("in_process", root, "u_1_ticker", "DELETE").result == {"removed": 1}
    assert tasks(data_dir) == {}


def test_user_object_cannot_schedule_another_object(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_1_ticker", USER_TICKER)
    write_object(root, "u_1_sneaky", CROSS_OBJECT)

    result = run_object("in_process", root, "u_1_sneaky", "GET")

    assert result.ok, result.error
    assert result.result["refused"].startswith("ScheduleError: an object may only schedule its own")
    assert tasks(data_dir) == {}


def test_user_object_minimum_interval_and_missing_method(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_1_ticker", USER_TICKER)

    too_fast = run_object("in_process", root, "u_1_ticker", "GET", {"every": 5}).result
    assert "at least 60 for a user object" in too_fast["refused"]
    missing = run_object("in_process", root, "u_1_ticker", "GET", {"method": "nope"}).result
    assert "no function 'nope'" in missing["refused"]
    assert tasks(data_dir) == {}


def test_per_user_cap_on_scheduled_methods(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_schedule.USER_MAX_TASKS_ENV, "2")
    for name in ("a", "b", "c"):
        write_object(root, f"u_1_{name}", USER_TICKER)
    write_object(root, "u_2_a", USER_TICKER)
    object_schedule.schedule("tools_weather", "tick", 30, base_dir=data_dir)  # system: not counted

    assert "task" in run_object("in_process", root, "u_1_a", "GET").result
    assert "task" in run_object("in_process", root, "u_1_b", "GET").result
    assert "task" in run_object("in_process", root, "u_1_b", "GET", {"every": 120}).result  # update, not new
    refused = run_object("in_process", root, "u_1_c", "GET").result["refused"]
    assert "user 1 already has 2 scheduled method(s); the limit is 2" in refused
    assert "task" in run_object("in_process", root, "u_2_a", "GET").result  # another user's own budget
    assert sorted(tasks(data_dir)) == [
        "task_obj.tools_weather.tick", "task_obj.u_1_a.tick", "task_obj.u_1_b.tick", "task_obj.u_2_a.tick"]


def test_daemon_runs_a_user_objects_scheduled_method_in_the_sandbox(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    (root / "triggers").mkdir()
    (root / "triggers" / "scheduler.py").write_text("def POST(request):\n    return {}\n")
    write_object(root, "u_1_ticker", USER_TICKER)
    run_object("in_process", root, "u_1_ticker", "GET")
    manager = object_state.ObjectStateManager("scheduler", base_dir=data_dir)
    row = json.loads(manager.get("task_obj.u_1_ticker.tick"))
    manager.set("task_obj.u_1_ticker.tick", json.dumps({**row, "next_run": 1}))

    object_daemon.process_scheduler(PythonObjectRuntime())

    assert object_state.get_object_state("u_1_ticker", data_dir)["ticks"] == 1
    assert tasks(data_dir)["task_obj.u_1_ticker.tick"]["run_count"] == 1


def test_every_refusal_is_a_schedule_error_and_a_value_error(isolation, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_1_ticker", textwrap.dedent('''
        def tick():
            return 1

        def GET(request):
            kind = request.get("case")
            calls = {
                "interval": lambda: _schedule(1, "tick"),
                "missing": lambda: _schedule(60, "nope"),
                "verb": lambda: _schedule(60, "GET"),
                "badname": lambda: _unschedule("../x"),
            }
            try:
                calls[kind]()
            except ValueError as exc:
                return {"type": type(exc).__name__, "value_error": True}
            return {"type": None}
    '''))
    for case in ("interval", "missing", "verb", "badname"):
        result = run_object("in_process", root, "u_1_ticker", "GET", {"case": case})
        assert result.ok, result.error
        assert result.result == {"type": "ScheduleError", "value_error": True}, case
    assert tasks(data_dir) == {}


@pytest.mark.parametrize(
    "verb", ["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"]
)
def test_http_verb_names_cannot_be_scheduled(tmp_path, monkeypatch, verb):
    data_dir, _ = configure(monkeypatch, tmp_path)
    with pytest.raises(object_schedule.ScheduleError, match="HTTP method name"):
        object_schedule.schedule("tools_weather", verb, 60, base_dir=data_dir)
    with pytest.raises(object_schedule.ScheduleError):
        object_schedule.unschedule("tools_weather", verb, base_dir=data_dir)
    assert tasks(data_dir) == {}
    assert object_schedule.ScheduleError.__mro__[1] is ValueError
