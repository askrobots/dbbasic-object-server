"""``_schedule`` / ``_unschedule``: objects keep themselves fresh (object_schedule).

Objects ported from the askrobots server (weather and RSS caches, a scan
processor) schedule their own methods. Without these helpers they load,
answer once and never refresh again -- silently, because every one of
them guards with ``if not _schedule: return``. These tests pin that the
helpers exist in every execution mode, write exactly one daemon task per
(object, method), and that the daemon then actually runs the method.
"""
from __future__ import annotations

import json
import textwrap

import pytest

import object_daemon
import object_schedule
import object_state
from python_object_runtime import PythonObjectRuntime
from runtime_modes import MODES, configure, run_object, write_object

SCHEDULER_SOURCE = "def POST(request):\n    return {'ok': True}\n"

SELF_SCHEDULING = textwrap.dedent('''
    _schedule = None
    _unschedule = None

    def tick():
        _state_manager.increment("ticks")
        return {"ticked": True}

    def GET(request):
        return {"scheduled": _schedule(request.get("every", 30), request.get("method", "tick"))["id"]}

    def DELETE(request):
        return {"removed": _unschedule(request.get("method"))}
''')


def tasks(data_dir):
    state = object_state.get_object_state("scheduler", data_dir)
    return {key: json.loads(value) for key, value in state.items() if key.startswith("task_")}


def install_scheduler(root):
    (root / "triggers").mkdir(parents=True, exist_ok=True)
    (root / "triggers" / "scheduler.py").write_text(SCHEDULER_SOURCE)


def make_due(data_dir, key):
    manager = object_state.ObjectStateManager("scheduler", base_dir=data_dir)
    row = json.loads(manager.get(key))
    row["next_run"] = 1
    manager.set(key, json.dumps(row))


def tick(data_dir):
    object_daemon.process_scheduler(PythonObjectRuntime())


@pytest.mark.parametrize("mode", MODES)
def test_schedule_writes_one_task_and_reschedule_updates_it_in_every_mode(mode, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_weather", SELF_SCHEDULING)

    first = run_object(mode, root, "tools_weather", "GET", {"every": 30})
    assert first.ok, first.error
    again = run_object(mode, root, "tools_weather", "GET", {"every": 30})
    assert again.ok, again.error
    rows = tasks(data_dir)
    assert list(rows) == ["task_obj.tools_weather.tick"]
    row = rows["task_obj.tools_weather.tick"]
    assert (row["kind"], row["type"], row["schedule"], row["method"]) == (
        "object_method", "interval", "30", "tick")

    run_object(mode, root, "tools_weather", "GET", {"every": 90})
    rows = tasks(data_dir)
    assert len(rows) == 1
    assert rows["task_obj.tools_weather.tick"]["interval_seconds"] == 90


@pytest.mark.parametrize("mode", MODES)
def test_unschedule_one_method_or_all_in_every_mode(mode, tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_weather", SELF_SCHEDULING + "\ndef refresh():\n    return 1\n")
    run_object(mode, root, "tools_weather", "GET", {"method": "tick"})
    run_object(mode, root, "tools_weather", "GET", {"method": "refresh"})
    assert len(tasks(data_dir)) == 2

    removed = run_object(mode, root, "tools_weather", "DELETE", {"method": "tick"})
    assert removed.result == {"removed": 1}
    assert list(tasks(data_dir)) == ["task_obj.tools_weather.refresh"]

    run_object(mode, root, "tools_weather", "GET", {"method": "tick"})
    removed = run_object(mode, root, "tools_weather", "DELETE", {})
    assert removed.result == {"removed": 2}
    assert tasks(data_dir) == {}


def test_rescheduling_the_same_interval_keeps_next_run(tmp_path, monkeypatch):
    """Ported objects call _schedule on every GET in a fresh process; if that
    pushed next_run forward each time, a busy object would never refresh."""
    data_dir, root = configure(monkeypatch, tmp_path)
    object_schedule.schedule("tools_weather", "tick", 30, base_dir=data_dir, now=1000)
    object_schedule.schedule("tools_weather", "tick", 30, base_dir=data_dir, now=1020)
    assert tasks(data_dir)["task_obj.tools_weather.tick"]["next_run"] == 1030
    object_schedule.schedule("tools_weather", "tick", 60, base_dir=data_dir, now=1020)
    assert tasks(data_dir)["task_obj.tools_weather.tick"]["next_run"] == 1080


def test_registered_guard_pattern_sees_a_truthy_schedule(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_rss", textwrap.dedent('''
        _schedule = None
        _scheduler_registered = False

        def _ensure_scheduler():
            global _scheduler_registered
            if _scheduler_registered or not _schedule:
                return False
            _schedule(1200, 'refresh')
            _scheduler_registered = True
            return True

        def refresh():
            return {}

        def GET(request):
            return {"registered": _ensure_scheduler()}
    '''))
    assert run_object("in_process", root, "tools_rss", "GET").result == {"registered": True}
    assert list(tasks(data_dir)) == ["task_obj.tools_rss.refresh"]


def test_system_object_minimum_interval_and_missing_method_are_refused(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "tools_weather", SELF_SCHEDULING)
    too_fast = run_object("in_process", root, "tools_weather", "GET", {"every": 1})
    assert not too_fast.ok and "at least 5" in too_fast.error.message
    missing = run_object("in_process", root, "tools_weather", "GET", {"method": "nope"})
    assert not missing.ok and "no function 'nope'" in missing.error.message
    private = run_object("in_process", root, "tools_weather", "GET", {"method": "_helper"})
    assert not private.ok
    assert tasks(data_dir) == {}

    monkeypatch.setenv(object_schedule.MIN_INTERVAL_ENV, "1")
    assert run_object("in_process", root, "tools_weather", "GET", {"every": 1}).ok


def test_daemon_tick_runs_a_due_scheduled_method_once(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    install_scheduler(root)
    write_object(root, "tools_weather", SELF_SCHEDULING)
    run_object("in_process", root, "tools_weather", "GET", {"every": 30})
    key = "task_obj.tools_weather.tick"

    tick(data_dir)  # not due yet
    assert object_state.get_object_state("tools_weather", data_dir).get("ticks") is None

    make_due(data_dir, key)
    tick(data_dir)
    tick(data_dir)  # next_run moved 30s on: no second run
    assert object_state.get_object_state("tools_weather", data_dir)["ticks"] == 1
    row = tasks(data_dir)[key]
    assert row["run_count"] == 1
    assert row["next_run"] == row["last_run"] + 30


def test_a_method_that_unschedules_itself_stays_unscheduled(tmp_path, monkeypatch):
    """The daemon writes run bookkeeping back after the method returns; it
    must not resurrect a row the method just deleted."""
    data_dir, root = configure(monkeypatch, tmp_path)
    install_scheduler(root)
    write_object(root, "tools_once", textwrap.dedent('''
        def finish():
            _unschedule('finish')
            return {}

        def GET(request):
            return _schedule(30, 'finish')
    '''))
    run_object("in_process", root, "tools_once", "GET")
    make_due(data_dir, "task_obj.tools_once.finish")
    tick(data_dir)
    assert tasks(data_dir) == {}


def test_daemon_skips_and_logs_a_task_whose_object_or_method_is_gone(tmp_path, monkeypatch, capsys):
    data_dir, root = configure(monkeypatch, tmp_path)
    install_scheduler(root)
    object_daemon._REPORTED_GONE.clear()
    path = write_object(root, "tools_weather", SELF_SCHEDULING + "\ndef refresh():\n    return 1\n")
    run_object("in_process", root, "tools_weather", "GET", {"method": "refresh"})
    make_due(data_dir, "task_obj.tools_weather.refresh")
    path.write_text(SELF_SCHEDULING)  # refresh() removed
    tick(data_dir)
    out = capsys.readouterr().out
    assert "tools_weather has no method 'refresh' any more; skipped" in out
    row = tasks(data_dir)["task_obj.tools_weather.refresh"]
    assert row["run_count"] == 0 and "skipped" in row["error"] and row["next_run"] > 1

    object_schedule.schedule("tools_gone", "tick", 30, base_dir=data_dir)
    make_due(data_dir, "task_obj.tools_gone.tick")
    tick(data_dir)
    assert "object tools_gone no longer exists; skipped" in capsys.readouterr().out


def test_destroying_an_object_removes_its_scheduled_tasks(tmp_path, monkeypatch):
    from test_destroy_object import destroy
    from test_object_server import auth_headers, enable_source_writes, write_source

    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    write_source(root / "tools" / "weather.py", SELF_SCHEDULING)
    enable_source_writes(monkeypatch, root, data_dir)
    object_schedule.schedule("tools_weather", "tick", 30, base_dir=data_dir)
    object_schedule.schedule("tools_other", "tick", 30, base_dir=data_dir)

    status, _, payload = destroy("tools_weather", headers=auth_headers())

    assert status == 200 and payload["unscheduled"] == 1
    assert list(tasks(data_dir)) == ["task_obj.tools_other.tick"]


# A port of the askrobots examples/basics/ticker.py pattern, unchanged in
# shape: module-level None placeholders the runtime overwrites, start()
# schedules tick() which takes NO arguments, stop() unschedules it.
TICKER = textwrap.dedent('''
    import time

    _logger = None
    _state_manager = None
    _schedule = None
    _unschedule = None

    def start(request=None):
        interval = 5
        if _state_manager:
            _state_manager.set('ticks', 0)
            _state_manager.set('running', True)
        if _schedule:
            _schedule(interval, 'tick')
        return {'status': 'ok', 'interval': interval}

    def tick():
        if not _state_manager:
            return
        ticks = _state_manager.get('ticks', 0)
        ticks += 1
        _state_manager.set('ticks', ticks)
        _state_manager.set('last_tick', time.time())
        return {'ticks': ticks}

    def stop(request=None):
        if _unschedule:
            _unschedule('tick')
        if _state_manager:
            _state_manager.set('running', False)
        return {'status': 'ok'}

    def POST(request):
        action = request.get('action')
        if action == 'start':
            return start()
        if action == 'stop':
            return stop()
        return {'status': 'error'}

    def GET(request):
        return {'ticks': _state_manager.get('ticks', 0), 'running': _state_manager.get('running', False)}
''')


def test_ported_ticker_ticks_on_schedule_in_a_daemon_pass(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    install_scheduler(root)
    write_object(root, "basics_ticker", TICKER)

    assert run_object("pool", root, "basics_ticker", "POST", {"action": "start"}).ok
    key = "task_obj.basics_ticker.tick"
    for _ in range(3):
        make_due(data_dir, key)
        tick(data_dir)
    assert run_object("in_process", root, "basics_ticker", "GET").result["ticks"] == 3

    assert run_object("spawn", root, "basics_ticker", "POST", {"action": "stop"}).ok
    assert tasks(data_dir) == {}


def test_http_cannot_call_a_lowercase_function_as_a_method(tmp_path, monkeypatch):
    """Scheduling by function name must not open a door for HTTP: only the
    daemon's named-method request reaches tick()."""
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "basics_ticker", TICKER)
    result = run_object("in_process", root, "basics_ticker", "tick")
    assert not result.ok and result.error.type == "MethodNotSupportedError"
