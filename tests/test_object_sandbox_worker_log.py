"""A warm or spare user-code worker that dies says why, once per cause.

The fork server once died at every start (its own RLIMIT_AS was below what a
free-threaded interpreter had already reserved); every call quietly took the
single-use path for days and nothing was logged. These tests pin the log
line, the rate limit, and that the fallback still answers the call.
"""
from __future__ import annotations

import logging
import os
import signal
import time

import pytest

import object_sandbox
from runtime_modes import configure, run_object, write_object

LOGGER = "dbbasic.object_sandbox"
SECRET = "s3cret-marker-in-the-source"
SOURCE = f"""
def GET(request):
    return {{"ok": True, "note": "{SECRET}"}}
"""


@pytest.fixture(autouse=True)
def _clean():
    object_sandbox.shutdown()
    object_sandbox._WORKER_LOG.reset()
    yield
    object_sandbox.shutdown()
    object_sandbox._WORKER_LOG.reset()


@pytest.fixture
def unsafe_dev(monkeypatch):
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    monkeypatch.delenv(object_sandbox.MEMORY_MB_ENV, raising=False)


def _needs_own_workers():
    if object_sandbox._boot_config()["separated"]:
        pytest.skip("the launcher's workers run as another user: this test cannot signal them")


def _lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


def _wait_for(caplog, text, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = [line for line in _lines(caplog) if text in line]
        if found:
            return found
        time.sleep(0.02)
    pytest.fail(f"no warning containing {text!r}; got {_lines(caplog)}")


# -- the rate limit (every platform) ---------------------------------------


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_first_occurrence_is_logged_then_one_line_a_minute_with_a_count():
    said = []
    clock = _Clock()
    log = object_sandbox._RateLimitedLog(emit=said.append, interval=60.0, clock=clock)

    assert log.warn("fork server|exited", "fork server died") is True
    for _ in range(500):  # a crash loop
        clock.now += 0.1
        assert log.warn("fork server|exited", "fork server died") is False
    assert said == ["fork server died"]

    clock.now += 60.0
    assert log.warn("fork server|exited", "fork server died") is True
    assert len(said) == 2
    assert "500 more like this" in said[1]

    # A quiet minute: the next one is said plainly, with no count.
    clock.now += 61.0
    assert log.warn("fork server|exited", "fork server died") is True
    assert said[2] == "fork server died"


def test_each_cause_has_its_own_limit_and_the_number_of_causes_is_bounded():
    said = []
    clock = _Clock()
    log = object_sandbox._RateLimitedLog(emit=said.append, interval=60.0, clock=clock)
    assert log.warn("a", "first a")
    assert log.warn("b", "first b")
    assert not log.warn("a", "again a")
    assert said == ["first a", "first b"]

    for n in range(object_sandbox._MAX_LOG_CAUSES * 3):
        log.warn(f"cause-{n}", f"line {n}")
    assert len(log._seen) <= object_sandbox._MAX_LOG_CAUSES + 1
    assert len(said) <= object_sandbox._MAX_LOG_CAUSES + 1


def test_the_hint_names_the_memory_limit_only_when_the_death_looks_like_it():
    hint = object_sandbox._death_hint
    env = object_sandbox.MEMORY_MB_ENV
    # MemoryError in the boot error or the stderr tail
    assert env in hint(3, 30.0, False, "MemoryError: cannot allocate")
    # SIGKILL or SIGSEGV soon after start
    assert env in hint(-signal.SIGKILL, 0.4, True)
    assert env in hint(-signal.SIGSEGV, 2.0, True)
    # a failed exit within the first second, before it was ready
    assert env in hint(3, 0.2, False)
    # none of those
    assert hint(-signal.SIGKILL, 600.0, True) == ""
    assert hint(-signal.SIGTERM, 0.1, True) == ""
    assert hint(1, 0.2, True) == ""      # it was ready: user code ended it
    assert hint(0, 0.2, False) == ""
    assert hint(None, None, False) == ""


def test_the_line_says_which_worker_how_it_ended_and_its_limit():
    said = []
    log = object_sandbox._RateLimitedLog(emit=said.append)

    class Dead:
        pid = 4321
        memory_limit = 512 * 1024 * 1024
        started = time.monotonic()
        ready = True

    original = object_sandbox._WORKER_LOG
    object_sandbox._WORKER_LOG = log
    try:
        object_sandbox._log_worker_death("fork server", Dead(), "stopped answering", status=-signal.SIGKILL)
        object_sandbox._log_worker_death("spare worker", None, "failed to start",
                                         detail="OSError: no launcher", config={"limits": {"as": 64 * 1024 * 1024}})
    finally:
        object_sandbox._WORKER_LOG = original
    assert "fork server (pid 4321) stopped answering: killed by SIGKILL" in said[0]
    assert "memory limit 512 MiB" in said[0]
    assert object_sandbox.MEMORY_MB_ENV in said[0]
    assert "spare worker failed to start: exit status unknown, memory limit 64 MiB (OSError: no launcher)" in said[1]


# -- real workers -----------------------------------------------------------


def test_a_fork_server_that_cannot_start_is_logged_and_the_call_still_answers(
        tmp_path, monkeypatch, unsafe_dev, caplog):
    _data, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_hello", SOURCE)
    if not object_sandbox._FORK_SERVERS.supported(object_sandbox._boot_config()):
        pytest.skip("warm parents are not used on this platform")

    def refuse(self, deadline):
        raise object_sandbox._BootRefused("MemoryError: ")

    monkeypatch.setattr(object_sandbox._ForkServer, "wait_ready", refuse)
    caplog.set_level(logging.WARNING, logger=LOGGER)

    for _ in range(3):
        result = run_object("in_process", root, "u_7_hello")
        assert result.ok, result.error
        assert result.result["ok"] is True

    died = _wait_for(caplog, "fork server")
    assert "failed to start" in died[0]
    assert "memory limit 512 MiB" in died[0]
    assert object_sandbox.MEMORY_MB_ENV in died[0]  # the hint: its boot said MemoryError
    assert _wait_for(caplog, "single-use path")
    # Once per cause, however many calls follow inside the minute.
    for _ in range(3):
        assert run_object("in_process", root, "u_7_hello").ok
    time.sleep(0.2)
    lines = _lines(caplog)
    assert len([line for line in lines if line.startswith("user-code fork server")]) == 1
    assert len([line for line in lines if "single-use path" in line]) == 1
    for line in lines:
        assert SECRET not in line and "u_7" not in line and str(root) not in line


def test_a_killed_fork_server_is_logged_and_the_call_falls_back(tmp_path, monkeypatch, unsafe_dev, caplog):
    _data, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_hello", SOURCE)
    if not object_sandbox._FORK_SERVERS.supported(object_sandbox._boot_config()):
        pytest.skip("warm parents are not used on this platform")
    _needs_own_workers()
    caplog.set_level(logging.WARNING, logger=LOGGER)

    deadline = time.monotonic() + 15
    pid = None
    while pid is None and time.monotonic() < deadline:
        assert run_object("in_process", root, "u_7_hello").ok
        server = object_sandbox._FORK_SERVERS._servers.get("7")
        pid = server.worker.pid if server is not None else None
        time.sleep(0.05)
    if pid is None:
        pytest.fail("no fork server started")
    assert _lines(caplog) == []

    os.kill(pid, signal.SIGKILL)
    time.sleep(0.2)
    result = run_object("in_process", root, "u_7_hello")
    assert result.ok, result.error  # the single-use path answered

    died = _wait_for(caplog, "fork server")
    assert f"(pid {pid})" in died[0]
    assert "killed by SIGKILL" in died[0]
    assert "memory limit 512 MiB" in died[0]
    assert object_sandbox.MEMORY_MB_ENV in died[0]  # SIGKILL soon after start
    assert _wait_for(caplog, "single-use path")
    for line in _lines(caplog):
        assert SECRET not in line and "u_7" not in line and str(root) not in line


def test_a_spare_that_died_waiting_is_logged_and_replaced(tmp_path, monkeypatch, unsafe_dev, caplog):
    _data, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_hello", SOURCE)
    _needs_own_workers()
    monkeypatch.setenv(object_sandbox.WARM_USERS_ENV, "0")  # spares only
    caplog.set_level(logging.WARNING, logger=LOGGER)

    assert run_object("in_process", root, "u_7_hello").ok
    deadline = time.monotonic() + 10
    while not object_sandbox._POOL._idle and time.monotonic() < deadline:
        time.sleep(0.02)
    spares = list(object_sandbox._POOL._idle)
    if not spares:
        pytest.skip("no spares are kept in this configuration")
    for spare in spares:
        os.kill(spare.pid, signal.SIGKILL)
    time.sleep(0.2)

    result = run_object("in_process", root, "u_7_hello")
    assert result.ok, result.error
    died = _wait_for(caplog, "spare worker")
    assert "exited: killed by SIGKILL" in died[0]
    assert "memory limit 512 MiB" in died[0]


def test_a_worker_that_cannot_be_started_is_logged(tmp_path, monkeypatch, unsafe_dev, caplog):
    _data, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_hello", SOURCE)
    monkeypatch.setenv(object_sandbox.WARM_USERS_ENV, "0")
    caplog.set_level(logging.WARNING, logger=LOGGER)

    def no_worker(*_args, **_kwargs):
        raise OSError("cannot fork")

    monkeypatch.setattr(object_sandbox, "_Worker", no_worker)
    result = run_object("in_process", root, "u_7_hello")
    assert not result.ok
    line = _wait_for(caplog, "single-use worker failed to start")[0]
    assert "OSError: cannot fork" in line and "memory limit 512 MiB" in line
