"""Warm parents: one fork server per user, one fresh child per call.

A sandboxed call used to cost a whole worker boot (interpreter start,
imports, rlimits, Landlock: ~45 ms of CPU, ~7-13 ms of latency with spares
pre-started). A fork server is a booted worker that forks a child per call,
so the boot is paid once per user. What must not change is what a call can
see or leave behind:

- **Nothing carries from one call to the next**, not even for the same user:
  module globals, builtins, monkeypatched stdlib modules, the environment,
  the random generator, processes. Each child is forked from a parent that
  never ran user code and never held a request's data (the per-call pipes
  are passed to it as fds; source, payload and results never cross it).
- **Nothing is ever shared between users**: one fork server per user,
  never reused for another.
- **Fail closed**: when a fork server cannot be started or misbehaves, the
  call takes a single-use spare, as before -- never a less isolated path.

Plumbing tests run everywhere under ``unsafe-dev`` (the fork server works
without the wall); the wall tests need Linux with Landlock and the launcher
(run them in Linux Docker, see tests/test_object_sandbox_launcher.py).
"""
from __future__ import annotations

import os
import signal
import sys
import threading
import time

import pytest

import object_sandbox
from runtime_modes import configure, run_object, write_object
from test_object_sandbox import HAS_WALL, needs_wall


@pytest.fixture(autouse=True)
def _clean():
    object_sandbox.shutdown()
    yield
    object_sandbox.shutdown()


@pytest.fixture(params=["unsafe-dev", "walled"])
def mode(request, monkeypatch):
    if request.param == "walled":
        if not HAS_WALL:
            pytest.skip("needs Linux with Landlock ABI >= 4, a non-root user and the root sandbox launcher")
        monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    else:
        monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    return request.param


def run(root, object_id, method="GET", payload=None):
    return run_object("in_process", root, object_id, method, payload)


def _server_pid(owner):
    server = object_sandbox._FORK_SERVERS._servers.get(owner)
    return server.worker.pid if server is not None else None


def _warm(root, object_id, owner, seconds=15.0):
    """Call until this user's fork server is up; return its pid."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = run(root, object_id)
        assert result.ok, result.error
        if _server_pid(owner) is not None:
            return _server_pid(owner)
        time.sleep(0.05)
    pytest.fail(f"no fork server for user {owner}")


def _gone(pid, seconds=5.0):
    """True once ``pid`` no longer exists (as a live process or zombie)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if sys.platform.startswith("linux"):
            if not os.path.exists(f"/proc/{pid}"):
                return True
        else:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
        time.sleep(0.02)
    return False


WHO = """
import os
import signal
def GET(request):
    return {"pid": os.getpid(), "ppid": os.getppid(), "uid": os.getuid()}
"""


def test_calls_fork_from_the_users_own_warm_parent(tmp_path, monkeypatch, mode):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    seen = [run(root, "u_7_who").result for _ in range(5)]
    assert {r["ppid"] for r in seen} == {parent}  # the fast path, every time
    assert len({r["pid"] for r in seen}) == 5  # a fresh child per call
    if mode == "walled":
        assert {r["uid"] for r in seen} == {object_sandbox.launcher_info()["sandbox_uid"]}


LEAKY = """
import builtins, json, os, random, string, sys

STATE = []

def GET(request):
    seen = {
        "module_global": list(STATE),
        "builtins": getattr(builtins, "LEAKED", None),
        "json_patched": getattr(json, "LEAKED", None),
        "stdlib_replaced": string.capwords.__name__ != "capwords",
        "environ": os.environ.get("LEAKED"),
        "planted_module": "planted_by_an_earlier_call" in sys.modules,
        "random": random.random(),
    }
    # Not "MARK" + "ER-": the compiler folds that into one constant in this
    # function's co_consts, a tuple the scan below finds in every call on
    # Python 3.10-3.13 (gc stops tracking it only from 3.14). And this source
    # text is itself in the child's memory, so the whole word must not be
    # spelled out in a comment either.
    marker = "".join(["MARK", "ER-"])
    seen["payload_in_memory"] = _scan(marker)
    STATE.append("call")
    builtins.LEAKED = "from an earlier call"
    json.LEAKED = "from an earlier call"
    string.capwords = lambda *a, **k: "hijacked"
    os.environ["LEAKED"] = "from an earlier call"
    sys.modules["planted_by_an_earlier_call"] = type(sys)("planted_by_an_earlier_call")
    return seen

def _scan(marker):
    import gc
    hits = 0
    for obj in gc.get_objects():
        try:
            if isinstance(obj, dict):
                values = list(obj.values())
            elif isinstance(obj, (list, tuple)):
                values = list(obj)
            else:
                continue
        except Exception:
            continue
        for value in values:
            if isinstance(value, (str, bytes)) and marker in (value if isinstance(value, str) else value.decode("latin-1")):
                hits += 1
    return hits
"""


def test_no_state_carries_from_one_call_to_the_next_of_the_same_user(tmp_path, monkeypatch, mode):
    """Call 1 plants everything it can in its process; call 2 of the same
    user's same object finds none of it, and its random generator is not a
    replay. Call 1's payload (another visitor's data, say) is not in call
    2's memory either: the fork server never held it."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_leaky", LEAKY)
    _warm(root, "u_7_leaky", "7")
    # A list, not a bare string: gc does not track a dict holding only strings
    # (before 3.14), so the scan could not see `{"secret": "MARKER-..."}` at all.
    first = run(root, "u_7_leaky", "GET", {"secret": ["MARKER-visitor-one"]})
    second = run(root, "u_7_leaky", "GET", {"other": "nothing"})
    assert first.ok and second.ok, (first.error, second.error)
    for result in (first, second):
        seen = result.result
        assert seen["module_global"] == [] and seen["builtins"] is None and seen["json_patched"] is None
        assert seen["stdlib_replaced"] is False and seen["environ"] is None and seen["planted_module"] is False
    assert first.result["payload_in_memory"] >= 1, "the scan cannot see a payload, so it proves nothing"
    assert second.result["payload_in_memory"] == 0
    assert first.result["random"] != second.result["random"]


def test_different_users_never_share_a_warm_parent(tmp_path, monkeypatch, mode):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    write_object(root, "u_8_who", WHO)
    seven = _warm(root, "u_7_who", "7")
    eight = _warm(root, "u_8_who", "8")
    assert seven != eight
    assert run(root, "u_7_who").result["ppid"] == seven
    assert run(root, "u_8_who").result["ppid"] == eight
    servers = object_sandbox._FORK_SERVERS._servers
    assert servers["7"].owner == "7" and servers["8"].owner == "8"
    config = object_sandbox._boot_config()
    assert object_sandbox._FORK_SERVERS.get("9", config) is None  # a third user gets its own, later


def test_the_owner_is_taken_from_the_id_and_must_agree_with_the_file(tmp_path):
    from pathlib import Path

    owner = object_sandbox._fork_server_owner
    assert owner("u_7_x", Path("/data/objects/users/7/x.py")) == "7"
    assert owner("u_7_x", None) == "7"
    assert owner("u_7_x", Path("/data/objects/users/8/x.py")) is None  # disagreement: spare path
    assert owner("tools_x", Path("/data/objects/users/7/x.py")) is None
    assert owner("tools_x", None) is None


PID_THEN = """
import os
import signal
def GET(request):
    _state_manager.set("pid", os.getpid())
    ACTION
    return {"pid": os.getpid()}
"""


def _stage(root, name, action):
    write_object(root, f"u_7_{name}", PID_THEN.replace("ACTION", action))


def test_a_child_is_killed_and_reaped_when_its_call_ends(tmp_path, monkeypatch, mode):
    data_dir, root = configure(monkeypatch, tmp_path)
    _stage(root, "plain", "pass")
    _warm(root, "u_7_plain", "7")
    result = run(root, "u_7_plain")
    assert result.ok
    assert _gone(result.result["pid"])


def test_a_child_that_answers_and_keeps_running_is_still_killed(tmp_path, monkeypatch, mode):
    """A forged result followed by more work: the server takes the first
    result, and the child is killed regardless of what it does next."""
    import object_state

    data_dir, root = configure(monkeypatch, tmp_path)
    forge = (
        "import time\n"
        "    ch = object.__getattribute__(_state_manager, '_channel')\n"
        "    ch.send({'t': 'result', 'ok': True, 'result': {'forged': True}})\n"
        "    time.sleep(30)"
    )
    _stage(root, "forger", forge)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    started = time.monotonic()
    result = run(root, "u_7_forger")
    assert time.monotonic() - started < 10
    assert result.ok and result.result == {"forged": True}
    pid = object_state.get_object_state("u_7_forger", data_dir)["pid"]
    assert _gone(pid)
    assert run(root, "u_7_who").result["ppid"] == parent  # the fork server is unharmed


def test_a_timeout_kills_the_child_and_keeps_the_warm_parent(tmp_path, monkeypatch, mode):
    import object_execution
    import object_state

    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_sandbox.TIMEOUT_ENV, "1")
    _stage(root, "spin", "while True: pass")
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    result = run(root, "u_7_spin")
    assert result.error.type == object_execution.TIMEOUT_ERROR_TYPE
    assert _gone(object_state.get_object_state("u_7_spin", data_dir)["pid"])
    after = run(root, "u_7_who")
    assert after.ok and after.result["ppid"] == parent


def test_a_protocol_violation_kills_the_child_not_the_warm_parent(tmp_path, monkeypatch, mode):
    import object_state

    data_dir, root = configure(monkeypatch, tmp_path)
    _stage(root, "garbage", "os.write(object.__getattribute__(_state_manager, '_channel').write_fd, b'\\xff' * 64)")
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    result = run(root, "u_7_garbage")
    assert result.error.type == object_sandbox.PROTOCOL_ERROR_TYPE
    assert _gone(object_state.get_object_state("u_7_garbage", data_dir)["pid"])
    assert run(root, "u_7_who").result["ppid"] == parent


def _children_of(pid):
    import subprocess

    if sys.platform.startswith("linux"):
        found = set()
        for task in os.listdir(f"/proc/{pid}/task"):
            with open(f"/proc/{pid}/task/{task}/children") as handle:
                found.update(int(x) for x in handle.read().split())
        return found
    done = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True)
    return {int(x) for x in done.stdout.split()}


def test_the_child_forked_ahead_is_replaced_when_it_dies(tmp_path, monkeypatch):
    """The fork server keeps one child forked ahead of the next call. If it
    is gone when the call comes, the call gets a freshly forked one."""
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    if object_sandbox._FORK_SERVERS._servers["7"].worker.process is None:
        pytest.skip("the fork server runs as the sandbox user: this process cannot signal its child")
    deadline = time.monotonic() + 5
    while not _children_of(parent) and time.monotonic() < deadline:
        time.sleep(0.02)
    [standby] = _children_of(parent)
    os.kill(standby, 9)
    result = run(root, "u_7_who")
    assert result.ok and result.result["ppid"] == parent and result.result["pid"] != standby
    assert run(root, "u_7_who").ok


def test_a_call_handed_to_a_dying_child_runs_on_a_fresh_one(tmp_path, monkeypatch):
    """SIGKILL is not instant: a child forked ahead can be killed and still
    take a call's pipes into its socket buffer before it is gone. It never
    read the request, so the call runs on a fresh child instead of failing.
    The death is pinned to that exact point: the child is stopped, handed
    the call, then killed before it can take it."""
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    server = object_sandbox._FORK_SERVERS._servers["7"]
    if server.worker.process is None:
        pytest.skip("the fork server runs as the sandbox user: this process cannot signal its child")
    for _ in range(3):
        deadline = time.monotonic() + 5
        while not _children_of(parent) and time.monotonic() < deadline:
            time.sleep(0.02)
        [standby] = _children_of(parent)
        os.kill(standby, signal.SIGSTOP)
        results = []
        caller = threading.Thread(target=lambda: results.append(run(root, "u_7_who")))
        caller.start()
        deadline = time.monotonic() + 5
        while server.active < 1 and time.monotonic() < deadline:  # handed over: "forked" came back
            time.sleep(0.005)
        assert server.active == 1
        os.kill(standby, 9)
        caller.join(10)
        [result] = results
        assert result.ok, result.error
        assert result.result["ppid"] == parent and result.result["pid"] != standby
        assert object_sandbox._FORK_SERVERS._servers["7"] is server  # no fallback to a spare


def test_a_child_that_took_its_call_and_died_is_never_run_again(tmp_path, monkeypatch, mode):
    """Only a child certain never to have read its request is replaced. One
    that ran the call and then died is the caller's error: never a second
    run of the same call."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    _warm(root, "u_7_who", "7")
    write_object(root, "u_7_die", "import os\ndef GET(request):\n    print('ran', flush=True)\n"
                                  "    os.kill(os.getpid(), 9)\n")
    calls = []
    real_fork = object_sandbox._ForkServer.fork

    def counting_fork(self, first=b""):
        calls.append(first)
        return real_fork(self, first)

    monkeypatch.setattr(object_sandbox._ForkServer, "fork", counting_fork)
    result = run(root, "u_7_die")
    assert not result.ok and result.error.type == "ObjectWorkerError"
    assert len(calls) == 1


def test_a_failing_call_finds_traceback_already_imported(tmp_path, monkeypatch, mode):
    """The customer-safe traceback of a failing call needs ``traceback``
    (~9 ms to import on Python 3.14): the fork server imports it once."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    _warm(root, "u_7_who", "7")
    write_object(root, "u_7_tb", "import sys\ndef GET(r):\n    raise ValueError('traceback' in sys.modules)\n")
    result = run(root, "u_7_tb")
    assert result.error.type == "ObjectMethodExecutionError"
    assert "ValueError: True" in result.error.message and 'File "tb.py", line 3' in result.error.message


def test_a_large_request_still_reaches_the_child(tmp_path, monkeypatch, mode):
    """Small run requests are written into the child's pipe before the fork
    server answers; one larger than that head start goes the ordinary way."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    big = "# " + "x" * (object_sandbox._PREWRITE_MAX * 3) + "\n" + WHO
    write_object(root, "u_7_big", big)
    for payload in ({}, {"blob": "y" * (object_sandbox._PREWRITE_MAX * 2)}):
        result = run(root, "u_7_big", "GET", payload)
        assert result.ok, result.error
        assert result.result["ppid"] == parent


def test_a_failed_warm_parent_falls_back_to_a_single_use_spare(tmp_path, monkeypatch, mode):
    """Fail closed: a fork server that stops answering is retired, the call
    runs on today's single-use path, and that user stays there for a while."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    object_sandbox._FORK_SERVERS._servers["7"].worker.kill()  # the fork server dies
    result = run(root, "u_7_who")
    assert result.ok and result.result["ppid"] != parent
    assert "7" not in object_sandbox._FORK_SERVERS._servers
    assert object_sandbox._FORK_SERVERS._cooldown["7"] > time.monotonic()
    time.sleep(0.3)
    assert run(root, "u_7_who").ok
    assert "7" not in object_sandbox._FORK_SERVERS._servers  # still cooling down: no new one yet


NEW_LAUNCHER = {"ok": True, "v": 1, "sandbox_uid": 64999, "sandbox_gid": 64999, "netns": False,
                "inet_sockets": True, "interfaces": ["lo"], "channels": ["pipes", "socket"]}


@pytest.mark.parametrize("setting, abi, mode, on, says", [
    # auto (the default): only where Landlock scopes signals
    ("", 4, "landlock", False, "off: Landlock ABI 4 cannot scope signals; set DBBASIC_USER_CODE_WARM_PARENTS=on"),
    ("auto", 5, "landlock", False, "or use a kernel with ABI >= 6"),
    ("auto", 6, "landlock", True, "on: Landlock ABI 6 scopes signals"),
    ("", 10, "landlock", True, "on: Landlock ABI 10 scopes signals"),
    ("", 0, object_sandbox.UNSAFE_DEV, True, "on (unsafe-dev, no wall)"),
    # explicit opt-in below ABI 6 says what it costs
    ("on", 4, "landlock", True, "on by opt-in (DBBASIC_USER_CODE_WARM_PARENTS=on) although Landlock ABI 4"),
    ("ON", 4, "landlock", True, "another user's code can kill or stop a warm parent"),
    # off always wins; an unknown value means auto
    ("off", 10, "landlock", False, "off (DBBASIC_USER_CODE_WARM_PARENTS=off)"),
    ("off", 0, object_sandbox.UNSAFE_DEV, False, "off (DBBASIC_USER_CODE_WARM_PARENTS=off)"),
    ("yes please", 4, "landlock", False, "off: Landlock ABI 4"),
])
def test_warm_parents_need_signal_scoping_unless_opted_in(setting, abi, mode, on, says):
    """Below Landlock ABI 6 a child could signal another user's long-lived
    warm parent (same sandbox uid): off by default there (stock Ubuntu 24.04,
    kernel 6.8, is ABI 4)."""
    decided, why = object_sandbox.warm_parent_decision(setting, 8, mode, abi, dict(NEW_LAUNCHER))
    assert decided is on
    assert says in why


def test_warm_users_zero_and_an_old_launcher_still_mean_off():
    decide = object_sandbox.warm_parent_decision
    assert decide("on", 0, "landlock", 10, dict(NEW_LAUNCHER)) == (
        False, "off (DBBASIC_USER_CODE_WARM_USERS=0): every call takes a single-use spare")
    old = {k: v for k, v in NEW_LAUNCHER.items() if k != "channels"}
    on, why = decide("on", 8, "landlock", 10, old)
    assert on is False and "too old" in why


def test_status_and_banner_say_why_warm_parents_are_off_on_abi_4(monkeypatch):
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    monkeypatch.delenv(object_sandbox.WARM_PARENTS_ENV, raising=False)
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: dict(NEW_LAUNCHER))
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 4)
    monkeypatch.setattr(object_sandbox, "protect_private_dirs", lambda: None)
    monkeypatch.setattr(object_sandbox.os, "geteuid", lambda: 1000)
    status = object_sandbox.isolation_status()
    assert status["warm_parents"]["enabled"] is False
    assert "Landlock ABI 4 cannot scope signals" in status["warm_parents"]["status"]
    assert "warm parents off: Landlock ABI 4" in object_sandbox._verdict(status)
    config = dict(object_sandbox._boot_config(), separated=True)
    assert object_sandbox._FORK_SERVERS.supported(config) is False
    assert object_sandbox._FORK_SERVERS.get("7", config) is None
    assert object_sandbox._FORK_SERVERS._starting == set()
    monkeypatch.setenv(object_sandbox.WARM_PARENTS_ENV, "on")
    assert object_sandbox._FORK_SERVERS.supported(config) is True
    assert "opt-in" in object_sandbox.isolation_status()["warm_parents"]["status"]


def test_no_warm_parents_when_turned_off_or_the_launcher_is_too_old(tmp_path, monkeypatch, mode):
    _data_dir, root = configure(monkeypatch, tmp_path)
    config = object_sandbox._boot_config()
    monkeypatch.setenv(object_sandbox.WARM_USERS_ENV, "0")
    assert object_sandbox._FORK_SERVERS.get("7", config) is None
    assert object_sandbox._FORK_SERVERS._starting == set()
    assert object_sandbox.isolation_status()["warm_parents"]["status"].startswith("off")
    monkeypatch.delenv(object_sandbox.WARM_USERS_ENV)
    assert object_sandbox.isolation_status()["warm_parents"]["max_users"] == object_sandbox.DEFAULT_WARM_USERS
    old = {"ok": True, "v": 1, "sandbox_uid": 64999, "sandbox_gid": 64999, "netns": False,
           "inet_sockets": True, "interfaces": ["lo"]}  # no "channels": an older launcher
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: dict(old))
    assert object_sandbox._FORK_SERVERS.supported(dict(config, separated=True)) is False
    assert object_sandbox._FORK_SERVERS.get("7", dict(config, separated=True)) is None
    assert "too old" in object_sandbox.isolation_status()["warm_parents"]["status"]


def test_least_recently_used_warm_parent_is_retired_past_the_cap(tmp_path, monkeypatch, mode):
    _data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_sandbox.WARM_USERS_ENV, "2")
    for uid in (7, 8, 9):
        write_object(root, f"u_{uid}_who", WHO)
    _warm(root, "u_7_who", "7")
    _warm(root, "u_8_who", "8")
    run(root, "u_7_who")  # 8 is now the least recently used
    _warm(root, "u_9_who", "9")
    assert set(object_sandbox._FORK_SERVERS._servers) == {"7", "9"}


def test_concurrent_calls_of_one_user_each_get_their_own_child(tmp_path, monkeypatch, mode):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_slow", "import os, time\ndef GET(r):\n    time.sleep(0.3)\n    return {'pid': os.getpid(), 'ppid': os.getppid()}\n")
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    results = []
    threads = [threading.Thread(target=lambda: results.append(run(root, "u_7_slow"))) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert all(r.ok for r in results)
    assert {r.result["ppid"] for r in results} == {parent}
    assert len({r.result["pid"] for r in results}) == 3


# -- the wall, inside a forked child -----------------------------------------------

ESCAPES = """
import ctypes, os, signal, socket

def _try(fn):
    try:
        fn()
    except BaseException as exc:
        return "denied: " + type(exc).__name__
    return "ALLOWED"

def _fork():
    pid = os.fork()
    if pid == 0:
        os._exit(0)

def _ptrace_parent():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.ptrace(16, os.getppid(), None, None) != 0:  # PTRACE_ATTACH
        raise OSError(ctypes.get_errno(), "ptrace")

def _grow():
    blob = bytearray(1024 * 1024 * 1024)
    return len(blob)

def GET(request):
    return {
        "fork": _try(_fork),
        "thread": _try(lambda: __import__("threading").Thread(target=lambda: None).start()),
        "setsid": _try(os.setsid),
        "signal_parent": _try(lambda: os.kill(os.getppid(), 0)),
        "ptrace_parent": _try(_ptrace_parent),
        "parent_memory": _try(lambda: open(f"/proc/{os.getppid()}/mem", "rb").read(1)),
        "write_tmp": _try(lambda: open("/tmp/planted-by-a-child", "w").write("x")),
        "tcp": _try(lambda: socket.create_connection(("127.0.0.1", 9), timeout=1)),
        "memory": _try(_grow),
        "exec": _try(lambda: os.execv("/bin/true", ["true"])),
    }
"""


@needs_wall
def test_a_forked_child_is_walled_like_a_single_use_worker(tmp_path, monkeypatch):
    """Inside the fast path's child: no processes or threads (RLIMIT_NPROC=0
    is set in the child), no way out of the fork server's session, no
    ptrace of or (ABI >= 6) signals to the fork server (a nested Landlock
    domain), no files, no TCP, a clean MemoryError at the memory limit."""
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_escape", ESCAPES)
    write_object(root, "u_7_who", WHO)
    parent = _warm(root, "u_7_who", "7")
    result = run(root, "u_7_escape")
    assert result.ok, result.error
    out = result.result
    allowed = {k: v for k, v in out.items() if v == "ALLOWED" and k != "signal_parent"}
    assert allowed == {}, f"a forked child could still: {allowed}"
    assert out["memory"] == "denied: MemoryError"
    if object_sandbox.landlock_abi() >= 6:
        assert out["signal_parent"] == "denied: PermissionError"
    assert not os.path.exists("/tmp/planted-by-a-child")
    assert run(root, "u_7_who").result["ppid"] == parent


ORPHAN = """
import ctypes, os, time
def GET(request):
    ctypes.CDLL(None).prctl(1, 0, 0, 0, 0)  # clear PR_SET_PDEATHSIG
    _state_manager.set("pid", os.getpid())
    time.sleep(30)
    return {}
"""


@needs_wall
def test_a_child_outliving_its_warm_parent_is_swept_by_the_launcher(tmp_path, monkeypatch):
    """A child that cleared its parent-death signal, when its fork server is
    killed mid-call: the launcher kills everything in the fork server's
    session, so the child does not survive as an orphan."""
    import object_state

    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_orphan", ORPHAN)
    write_object(root, "u_7_who", WHO)
    _warm(root, "u_7_who", "7")
    results = []
    thread = threading.Thread(target=lambda: results.append(run(root, "u_7_orphan")))
    thread.start()
    deadline = time.monotonic() + 10
    pid = None
    while time.monotonic() < deadline and pid is None:
        pid = (object_state.get_object_state("u_7_orphan", data_dir) or {}).get("pid")
        time.sleep(0.02)
    assert pid is not None
    object_sandbox._FORK_SERVERS._servers["7"].close()  # the connection closes: the launcher sweeps
    assert _gone(pid)
    thread.join(10)
    assert results and not results[0].ok


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the fork server only calls libc on Linux")
def test_a_fork_server_loads_libc_before_any_rlimit_tightens(monkeypatch):
    """The fork server calls prctl through libc (ctypes). A free-threaded
    interpreter has already reserved more address space than the 512 MiB
    RLIMIT_AS (about 1 GiB at start-up), so ``import ctypes`` after the limit
    is set raises MemoryError: the fork server died before its first fork,
    no warm parent ever came up, and every call quietly took a single-use
    spare. Without the wall (``unsafe-dev``) the boot must load libc first,
    as the walled boot does."""
    order = []
    monkeypatch.setattr(object_sandbox, "_syscall", lambda: order.append("libc"))
    monkeypatch.setattr(object_sandbox, "_set_rlimits", lambda *args, **kwargs: order.append("rlimits"))
    config = dict(object_sandbox._boot_config(), mode=object_sandbox.UNSAFE_DEV, fork_server=True)
    object_sandbox._worker_boot(None, config)
    assert order == ["libc", "rlimits"]
