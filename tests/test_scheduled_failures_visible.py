"""A scheduled method that fails must look failed.

The scheduling simulation (2026-12-01) found a method that raised, or hit the
memory limit, still counted as a run: run_count went up, the row had no error
and the object's log had no line. A broken job looked exactly like a healthy
one. The task row now carries last_error, last_error_at and
consecutive_failures, the target object's log gets an ERROR line, and the
scheduler board shows it.
"""
from __future__ import annotations

import json
import textwrap

import pytest

import object_daemon
import object_logs
import object_sandbox
import object_schedule
import object_state
from python_object_runtime import PythonObjectRuntime
from runtime_modes import configure, run_object, write_object

KEY = "task_obj.tools_job.work"

JOB = textwrap.dedent('''
    _schedule = None

    def work():
        if _state_manager.get("mode") == "fail":
            raise RuntimeError("the supplier feed is down")
        return {"ok": True}

    def GET(request):
        return _schedule(30, "work")
''')


def setup_job(monkeypatch, tmp_path, source=JOB, name="tools_job"):
    data_dir, root = configure(monkeypatch, tmp_path)
    (root / "triggers").mkdir(parents=True, exist_ok=True)
    (root / "triggers" / "scheduler.py").write_text("def POST(request):\n    return {}\n")
    write_object(root, name, source)
    object_daemon._REPORTED_GONE.clear()
    assert run_object("in_process", root, name, "GET").ok
    return data_dir, root


def row(data_dir, key=KEY):
    return json.loads(object_state.get_object_state("scheduler", data_dir)[key])


def run_due(data_dir, key=KEY):
    manager = object_state.ObjectStateManager("scheduler", base_dir=data_dir)
    task = json.loads(manager.get(key))
    task["next_run"] = 1
    manager.set(key, json.dumps(task))
    object_daemon.process_scheduler(PythonObjectRuntime())


def test_a_raising_method_records_the_error_and_counts_consecutive_failures(tmp_path, monkeypatch):
    data_dir, _root = setup_job(monkeypatch, tmp_path)
    object_state.ObjectStateManager("tools_job", data_dir).set("mode", "fail")

    run_due(data_dir)
    first = row(data_dir)
    assert "the supplier feed is down" in first["last_error"]
    assert first["last_error_at"] >= first["last_run"] > 0
    assert first["consecutive_failures"] == 1

    run_due(data_dir)
    assert row(data_dir)["consecutive_failures"] == 2

    logs = object_logs.get_object_logs("tools_job", data_dir, level="ERROR")
    assert len(logs) == 2
    assert "the supplier feed is down" in logs[0]["message"] and "work" in logs[0]["message"]


def test_a_success_resets_the_streak_but_keeps_the_last_error(tmp_path, monkeypatch):
    data_dir, _root = setup_job(monkeypatch, tmp_path)
    state = object_state.ObjectStateManager("tools_job", data_dir)
    state.set("mode", "fail")
    run_due(data_dir)
    state.set("mode", "ok")
    run_due(data_dir)
    healed = row(data_dir)
    assert healed["consecutive_failures"] == 0
    assert "supplier feed" in healed["last_error"]  # history survives


def test_a_healthy_method_has_no_error_fields(tmp_path, monkeypatch):
    data_dir, _root = setup_job(monkeypatch, tmp_path)
    run_due(data_dir)
    healthy = row(data_dir)
    assert healthy["run_count"] == 1
    assert "last_error" not in healthy and not healthy.get("consecutive_failures")
    assert object_logs.get_object_logs("tools_job", data_dir, level="ERROR") == []


def test_a_missing_method_is_recorded_as_a_failure_and_logged_once(tmp_path, monkeypatch):
    data_dir, root = setup_job(monkeypatch, tmp_path)
    write_object(root, "tools_job", "def GET(request):\n    return {}\n")  # work() removed

    run_due(data_dir)
    run_due(data_dir)
    missing = row(data_dir)
    assert "no method 'work'" in missing["last_error"]
    assert missing["consecutive_failures"] == 2
    assert missing["run_count"] == 0  # it never ran
    # the object log says so once, not every interval
    assert len(object_logs.get_object_logs("tools_job", data_dir, level="ERROR")) == 1


def test_a_timeout_of_a_user_method_is_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    monkeypatch.setenv(object_sandbox.TIMEOUT_ENV, "1")
    monkeypatch.setenv(object_schedule.MIN_INTERVAL_ENV, "1")
    source = textwrap.dedent('''
        def work():
            while True:
                pass

        def GET(request):
            return _schedule(60, "work")
    ''')
    try:
        data_dir, _root = setup_job(monkeypatch, tmp_path, source, name="u_7_spin")
        key = "task_obj.u_7_spin.work"
        run_due(data_dir, key)
        failed = row(data_dir, key)
        assert failed["consecutive_failures"] == 1
        assert "timed out" in failed["last_error"].lower() or "timeout" in failed["last_error"].lower()
        assert object_logs.get_object_logs("u_7_spin", data_dir, level="ERROR")
    finally:
        object_sandbox.shutdown()


def test_the_board_shows_a_failing_task_even_without_run_history(tmp_path, monkeypatch):
    import importlib.util

    data_dir, _root = setup_job(monkeypatch, tmp_path)
    object_state.ObjectStateManager("tools_job", data_dir).set("mode", "fail")
    run_due(data_dir)
    run_due(data_dir)

    spec = importlib.util.spec_from_file_location(
        "board", "packages/system-dashboard/objects/system/scheduler.py"
    )
    board = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(board)
    tasks, _ = board._tasks()
    html = board._task_rows_html(tasks, {})
    assert "failing x2" in html and "supplier feed is down" in html
