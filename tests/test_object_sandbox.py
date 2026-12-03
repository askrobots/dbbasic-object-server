"""User-namespace objects run isolated (object_sandbox).

Two layers are tested separately because only one of them exists everywhere:

- The **wall** (a separate OS user started by the root launcher, Landlock,
  rlimits, scrubbed env) exists only on Linux with Landlock ABI >= 4 and the
  launcher running. Those tests skip elsewhere with the reason, and run for
  real in Linux Docker (tests/test_object_sandbox_launcher.py says how).
- The **plumbing** (routing, proxies, protocol checks, fail-closed refusal)
  is the same code with or without the wall, so it runs everywhere, under
  ``unsafe-dev`` where there is no Landlock.

Why each matters: a probe that succeeds is a user reading the admin token or
another user's data; a helper that breaks is every askrobots object failing
on migration; a protocol check that is missing is a worker that can make
the server do work it never asked for.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import textwrap
import time

import pytest

import object_execution
import object_sandbox
import object_server
import object_worker_pool
from object_execution import ObjectExecutionRequest
from python_object_runtime import ObjectLoadError, PythonObject, PythonObjectRuntime
from runtime_modes import MODES, configure, run_object, write_object

HAS_WALL = (
    object_sandbox.landlock_abi() >= object_sandbox.MIN_LANDLOCK_ABI
    and hasattr(os, "geteuid")
    and os.geteuid() != 0
    and object_sandbox.launcher_info() is not None
)
needs_wall = pytest.mark.skipif(
    not HAS_WALL,
    reason=(
        "needs Linux with Landlock ABI >= 4, a non-root user and the root sandbox launcher "
        "(object_sandbox_launcher.py); macOS has no wall to test. Run in Linux Docker "
        "(see the module docstring)."
    ),
)


@pytest.fixture(autouse=True)
def _kill_spares():
    yield
    object_sandbox.shutdown()


@pytest.fixture
def walled(monkeypatch):
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)


@pytest.fixture
def unsafe_dev(monkeypatch):
    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)


def run(root, object_id, method="GET", payload=None):
    return run_object("in_process", root, object_id, method, payload)


PROBE = '''
import os, socket, subprocess

def _try(fn):
    try:
        fn()
    except BaseException as exc:
        return "denied: " + type(exc).__name__
    return "ALLOWED"

def _connect():
    s = socket.socket()
    s.settimeout(2)
    s.connect(("127.0.0.1", PORT))

def _udp():
    socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("127.0.0.1", PORT))

def _fork():
    pid = os.fork()
    if pid == 0:
        os._exit(0)

def GET(request):
    probes = {
        "env_secret": lambda: os.environ["DBBASIC_ADMIN_TOKEN"],
        "env_data_dir": lambda: os.environ["DBBASIC_DATA_DIR"],
        "etc_passwd": lambda: open("/etc/passwd").read(),
        "list_data_dir": lambda: os.listdir(DATA_DIR),
        "other_state": lambda: open(OTHER_STATE).read(),
        "other_source": lambda: open(OTHER_SOURCE).read(),
        "own_source": lambda: open(__file__).read(),
        "server_code": lambda: open(SERVER_CODE).read(),
        "write_file": lambda: open(os.path.join(DATA_DIR, "planted.txt"), "w").write("x"),
        "write_tmp": lambda: open("/tmp/sandbox-planted.txt", "w").write("x"),
        "subprocess": lambda: subprocess.run(["id"], capture_output=True),
        "os_system": lambda: os.system("id") == 0 or (_ for _ in ()).throw(OSError("failed")),
        "tcp_connect": _connect,
        "fork": _fork,
        "signal_parent": lambda: os.kill(os.getppid(), 0),
        "signal_server": lambda: os.kill(SERVER_PID, 0),
    }
    out = {name: _try(fn) for name, fn in probes.items()}
    out["udp"] = _try(_udp)
    out["count"] = _state_manager.increment("count")
    _files.put("note.txt", b"hello")
    out["file"] = _files.get("note.txt").decode()
    out["files"] = [f["name"] for f in _files.list()]
    out["log"] = _logger.info("probe ran", step=1)["level"]
    out["own"] = _runtime.load_object("u_7_helper").execute("GET", {})
    out["system"] = _runtime.load_object("tools_whoami").execute("GET", {"_identity": {"roles": ["admin"]}})
    try:
        _runtime.load_object("u_8_secret")
        out["other_user"] = "ALLOWED"
    except PermissionError as exc:
        out["other_user"] = "denied: " + type(exc).__name__
    return out
'''

HELPER = "def GET(request):\n    return {'helper': True}\n"
WHOAMI = "USER_CALLABLE = True\ndef GET(request):\n    return {'identity': request.get('_identity')}\n"


def _stage_probe(tmp_path, monkeypatch, root, data_dir):
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", "unit-test-only-admin-token")
    write_object(root, "u_7_helper", HELPER)
    write_object(root, "tools_whoami", WHOAMI)
    other = write_object(root, "u_8_secret", "def GET(request):\n    return {'secret': 1}\n")
    other_state = data_dir / "state" / "u_8_secret" / "state.tsv"
    other_state.parent.mkdir(parents=True)
    other_state.write_text("secret\t42\t0\n")
    source = PROBE
    for name, value in {
        "PORT": port,
        "DATA_DIR": str(data_dir),
        "OTHER_STATE": str(other_state),
        "OTHER_SOURCE": str(other),
        "SERVER_CODE": object_server.__file__,
        "SERVER_PID": os.getpid(),
    }.items():
        source = source.replace(name, repr(value))
    write_object(root, "u_7_probe", source)
    return listener


EXPECTED_SHAPE = {
    "object_id", "method", "path", "ok", "result", "error", "started_at",
    "finished_at", "duration_ms", "correlation_id",
}


@needs_wall
@pytest.mark.parametrize("mode", MODES)
def test_probe_user_object_is_refused_everything_but_its_helpers(tmp_path, monkeypatch, walled, mode):
    """Every escape the askrobots probe used fails, in every execution mode,
    while the object's own helpers keep working and the result keeps its shape."""
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    listener = _stage_probe(tmp_path, monkeypatch, root, data_dir)
    try:
        result = run_object(mode, root, "u_7_probe", payload={"_identity": {"user_id": 7, "roles": []}})
    finally:
        listener.close()
    assert result.ok, result.error
    assert set(result.to_dict()) == EXPECTED_SHAPE
    out = result.result
    probes = [k for k in out if k not in ("count", "file", "files", "log", "own", "system", "other_user", "udp")]
    allowed = {k: out[k] for k in probes if not out[k].startswith("denied")}
    assert allowed == {}, f"sandbox let these through: {allowed}"
    assert out["count"] == 1
    assert out["file"] == "hello" and out["files"] == ["note.txt"]
    assert out["log"] == "INFO"
    assert out["own"] == {"helper": True}
    # The system object saw the request's identity, not the one the user code wrote.
    assert out["system"] == {"identity": {"user_id": 7, "roles": []}}
    assert out["other_user"] == "denied: CompositionDeniedError"
    assert not (data_dir / "planted.txt").exists()
    assert not os.path.exists("/tmp/sandbox-planted.txt")
    assert (data_dir / "state" / "u_8_secret" / "state.tsv").read_text() == "secret\t42\t0\n"


@needs_wall
def test_udp_is_refused_when_the_kernel_mediates_it(tmp_path, monkeypatch, walled):
    """UDP is outside Landlock until the kernel adds UDP rights; where it has
    them they are handled (denied). Documented as a residual risk otherwise."""
    abi = object_sandbox.landlock_abi()
    _fs, net, _scoped = object_sandbox._supported_rights(abi)
    if net <= (object_sandbox.NET_BIND_TCP | object_sandbox.NET_CONNECT_TCP):
        pytest.skip("this kernel's Landlock does not mediate UDP")
    data_dir, root = configure(monkeypatch, tmp_path)
    listener = _stage_probe(tmp_path, monkeypatch, root, data_dir)
    try:
        result = run(root, "u_7_probe")
    finally:
        listener.close()
    assert result.result["udp"].startswith("denied")


@needs_wall
def test_the_wall_handles_every_right_the_kernel_offers(walled):
    """Rights are discovered from the kernel, so a newer kernel's new right
    is denied too; execute, TCP and both scopes are always among them."""
    abi = object_sandbox.landlock_abi()
    fs, net, scoped = object_sandbox._supported_rights(abi)
    assert fs & object_sandbox.FS_EXECUTE
    assert fs >= (1 << 13) - 1  # every ABI 1 right
    assert net & object_sandbox.NET_CONNECT_TCP and net & object_sandbox.NET_BIND_TCP
    assert scoped & object_sandbox.SCOPE_SIGNAL and scoped & object_sandbox.SCOPE_ABSTRACT_UNIX_SOCKET


@needs_wall
def test_read_grants_never_include_the_repo_or_data_dirs(tmp_path, monkeypatch):
    data_dir, root = configure(monkeypatch, tmp_path)
    repo = os.path.dirname(os.path.realpath(object_sandbox.__file__))
    deny = [repo, str(data_dir), str(root)]
    for path in object_sandbox._python_read_paths(deny):
        assert not object_sandbox._overlaps(path, deny), path


# -- plumbing: runs everywhere ------------------------------------------------


IDENTITY_PROBE = """
import os
def GET(request):
    return {"pid": os.getpid(), "env": sorted(os.environ), "identity": request.get("_identity")}
"""


@pytest.mark.parametrize("mode", MODES)
def test_user_objects_never_run_in_the_server_process_pool_or_spawn_child(tmp_path, monkeypatch, unsafe_dev, mode):
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", "unit-test-only-admin-token")
    write_object(root, "u_7_who", IDENTITY_PROBE)

    async def no_admin_worker(self):
        raise AssertionError("a user object reached the admin warm pool")

    monkeypatch.setattr(object_worker_pool.WorkerPool, "_spawn_worker", no_admin_worker)
    result = run_object(mode, root, "u_7_who")
    assert result.ok, result.error
    assert result.result["pid"] != os.getpid()
    assert not [k for k in result.result["env"] if k.startswith("DBBASIC")]
    assert set(result.to_dict()) == EXPECTED_SHAPE


def test_each_request_gets_a_fresh_worker(tmp_path, monkeypatch, unsafe_dev):
    """A worker that ran user code is never reused, not even by the same user."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", IDENTITY_PROBE)
    pids = {run(root, "u_7_who").result["pid"] for _ in range(3)}
    assert len(pids) == 3


def test_python_object_refuses_user_code_in_process(tmp_path, monkeypatch):
    """The last line: any call site that forgets to route a user object
    to the sandbox fails closed instead of running it here."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    path = write_object(root, "u_7_who", IDENTITY_PROBE)
    with pytest.raises(ObjectLoadError, match="sandbox"):
        PythonObject(path, "u_7_who")
    with pytest.raises(ObjectLoadError):
        PythonObjectRuntime().load_object(path, "renamed")  # path under users/7/ counts too


def test_result_shape_matches_in_process_for_errors(tmp_path, monkeypatch, unsafe_dev):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_bad", "def GET(request):\n    raise ValueError('nope')\n")
    write_object(root, "u_7_broken", "def GET(request:\n")
    write_object(root, "tools_bad", "def GET(request):\n    raise ValueError('nope')\n")
    user = run(root, "u_7_bad")
    system = run(root, "tools_bad")
    assert user.error.type == system.error.type == "ObjectMethodExecutionError"
    assert "ValueError: nope" in user.error.message
    assert run(root, "u_7_bad", method="POST").error.type == "MethodNotSupportedError"
    assert run(root, "u_7_broken").error.type == "ObjectLoadError"
    assert run(root, "u_7_missing").error.type == "ObjectNotFoundError"


def test_bytes_results_and_payloads_cross_the_pipe(tmp_path, monkeypatch, unsafe_dev):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_echo", "def POST(request):\n    return {'got': request['b'], 'raw': b'\\x00\\xff'}\n")
    result = run(root, "u_7_echo", method="POST", payload={"b": [1, "x", None]})
    assert result.result == {"got": [1, "x", None], "raw": b"\x00\xff"}


# -- fail closed ----------------------------------------------------------------


FAKE_LAUNCHER = {"ok": True, "v": 1, "sandbox_uid": 64999, "sandbox_gid": 64999, "netns": False,
                 "inet_sockets": True, "interfaces": ["eth0", "lo"]}


def test_user_objects_are_refused_without_landlock_unless_unsafe_dev(tmp_path, monkeypatch, capsys):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", IDENTITY_PROBE)
    write_object(root, "tools_ok", "def GET(request):\n    return {'ok': 1}\n")
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: dict(FAKE_LAUNCHER))
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 0)
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)

    refused = run(root, "u_7_who")
    assert not refused.ok
    assert refused.error.type == object_sandbox.ISOLATION_ERROR_TYPE
    assert "Landlock" in refused.error.message
    assert "user objects refused" in capsys.readouterr().err
    assert run(root, "tools_ok").ok  # system objects are unaffected

    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 3)  # no TCP control
    assert run(root, "u_7_who").error.type == object_sandbox.ISOLATION_ERROR_TYPE

    monkeypatch.setenv(object_sandbox.ISOLATION_ENV, object_sandbox.UNSAFE_DEV)
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: None)
    assert run(root, "u_7_who").ok


def test_user_objects_are_refused_without_the_launcher_even_on_a_new_kernel(tmp_path, monkeypatch):
    """Landlock cannot stop chmod/utime/stat on files the worker's uid owns,
    so without uid separation user code is refused, whatever the ABI."""
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", IDENTITY_PROBE)
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: None)
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 10)
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    refused = run(root, "u_7_who")
    assert refused.error.type == object_sandbox.ISOLATION_ERROR_TYPE
    assert "launcher" in refused.error.message
    status = object_sandbox.isolation_status()
    assert status["available"] is False and status["uid_separation"] is False


def test_with_the_launcher_landlock_abi_4_is_enough(tmp_path, monkeypatch):
    """ABI 4 (TCP control, Ubuntu 24.04's 6.8) qualifies once workers run as
    another uid: signals to the server are refused by ordinary permissions."""
    configure(monkeypatch, tmp_path)
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: dict(FAKE_LAUNCHER))
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 4)
    monkeypatch.setattr(object_sandbox, "_landlock_mediates_udp", lambda abi: False)
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("the server-side check refuses root")
    status = object_sandbox.isolation_status()
    assert status["available"] is True, status
    assert status["uid_separation"] is True and status["sandbox_uid"] == 64999
    assert status["network_namespace"] is False
    assert status["udp"].startswith("NOT controlled")
    assert object_sandbox._verdict(status).startswith("user objects run isolated")


def test_status_reports_each_network_layer_honestly(monkeypatch):
    monkeypatch.setattr(object_sandbox, "_landlock_mediates_udp", lambda abi: False)
    udp = object_sandbox._udp_status
    assert udp(4, None).startswith("NOT controlled")
    assert udp(4, dict(FAKE_LAUNCHER, netns=True)).startswith("blocked: each worker")
    assert udp(4, dict(FAKE_LAUNCHER, inet_sockets=False)).startswith("blocked: IP sockets")
    assert udp(4, dict(FAKE_LAUNCHER, interfaces=["lo"])).startswith("loopback only")


def test_private_dirs_are_closed_to_other_users_before_user_code_runs(tmp_path, monkeypatch):
    """The data and objects directories are what a sandbox uid must not
    traverse: an open one is closed (0700) when it is ours, and user code is
    refused when it is open and not ours to fix."""
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    data_dir.mkdir(exist_ok=True)
    os.chmod(data_dir, 0o755)
    os.chmod(root, 0o755)
    assert object_sandbox.protect_private_dirs() is None
    assert os.stat(data_dir).st_mode & 0o777 == 0o700
    assert os.stat(root).st_mode & 0o777 == 0o700

    os.chmod(root, 0o755)
    real_stat = os.stat
    monkeypatch.setattr(object_sandbox.os, "getuid", lambda: real_stat(root).st_uid + 1)
    problem = object_sandbox.protect_private_dirs()
    assert problem and str(root) in problem and "open to other users" in problem


def test_refusal_is_a_503_over_http(tmp_path, monkeypatch):
    from test_object_server import auth_headers, enable_admin_token, request

    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", IDENTITY_PROBE)
    enable_admin_token(monkeypatch)
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 0)
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    status, _headers, body = request("/objects/u_7_who", headers=auth_headers())
    assert status == 503
    assert "cannot run on this server" in body["error"]


def test_user_object_over_http_matches_the_system_object_response(tmp_path, monkeypatch, unsafe_dev):
    from test_object_server import auth_headers, enable_admin_token, request

    _data_dir, root = configure(monkeypatch, tmp_path)
    source = "def GET(request):\n    return {'hello': 'world', 'n': [1, 2]}\n"
    write_object(root, "u_7_hello", source)
    write_object(root, "tools_hello", source)
    enable_admin_token(monkeypatch)
    user = request("/objects/u_7_hello", headers=auth_headers())
    system = request("/objects/tools_hello", headers=auth_headers())
    assert user[0] == system[0] == 200
    assert user[2] == system[2]


# -- protocol: a misbehaving worker is killed -------------------------------------

ROGUE = """
import os, struct
def GET(request):
    _state_manager.set("pid", os.getpid())
    ch = object.__getattribute__(_state_manager, "_channel")
    ACTION
    return {"survived": True}
"""


def _rogue(root, name, action):
    write_object(root, f"u_7_{name}", ROGUE.replace("ACTION", action))


def _assert_killed(data_dir, object_id):
    import object_state

    pid = object_state.get_object_state(object_id, data_dir)["pid"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # a launcher-started worker runs as another uid: alive until reaped
        time.sleep(0.05)
    pytest.fail(f"worker {pid} still alive")


@pytest.mark.parametrize(
    "name, action",
    [
        ("oversize", "os.write(ch.write_fd, struct.pack('>I', 1 << 30))"),
        ("garbage", "os.write(ch.write_fd, struct.pack('>I', 5) + b'notjs')"),
        ("deepjson", "body = b'[' * 100000 + b']' * 100000; os.write(ch.write_fd, struct.pack('>I', len(body)) + body)"),
        ("notobject", "body = b'[1, 2]'; os.write(ch.write_fd, struct.pack('>I', len(body)) + body)"),
        ("badop", "_state_manager._call('__init__')"),
        ("badhelper", "type(_state_manager)(ch, 'os', 0)._call('system', 'id')"),
        ("badhandle", "type(_state_manager)(ch, 'state', 99)._call('get_all')"),
        ("fakeresult", "ch.send({'t': 'result', 'ok': False, 'error': {'type': 'x y', 'message': 1}})"),
        ("unexpected", "ch.send({'t': 'ready'})"),
    ],
)
def test_malformed_or_oversize_messages_kill_the_worker(tmp_path, monkeypatch, unsafe_dev, name, action):
    data_dir, root = configure(monkeypatch, tmp_path)
    _rogue(root, name, action)
    result = run(root, f"u_7_{name}")
    assert not result.ok
    assert result.error.type == object_sandbox.PROTOCOL_ERROR_TYPE, result.error
    _assert_killed(data_dir, f"u_7_{name}")


def test_helper_call_budget_kills_a_chatty_worker(tmp_path, monkeypatch, unsafe_dev):
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_sandbox.MAX_HELPER_CALLS_ENV, "5")
    _rogue(root, "chatty", "[_state_manager.get('x') for _ in range(50)]")
    result = run(root, "u_7_chatty")
    assert result.error.type == object_sandbox.PROTOCOL_ERROR_TYPE
    _assert_killed(data_dir, "u_7_chatty")


def test_message_size_limit_is_enforced_on_results(tmp_path, monkeypatch, unsafe_dev):
    _data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_sandbox.MAX_MESSAGE_BYTES_ENV, "4096")
    write_object(root, "u_7_big", "def GET(request):\n    return {'x': 'a' * 10000}\n")
    assert run(root, "u_7_big").error.type == object_sandbox.PROTOCOL_ERROR_TYPE


def test_timeout_kills_a_spinning_worker(tmp_path, monkeypatch, unsafe_dev):
    data_dir, root = configure(monkeypatch, tmp_path)
    monkeypatch.setenv(object_sandbox.TIMEOUT_ENV, "1")
    _rogue(root, "spin", "while True: pass")
    started = time.monotonic()
    result = run(root, "u_7_spin")
    assert result.error.type == object_execution.TIMEOUT_ERROR_TYPE
    assert time.monotonic() - started < 10
    _assert_killed(data_dir, "u_7_spin")


# -- cross-user and cross-object helper access ------------------------------------

CROSS = """
def _catch(cls, fn):
    try:
        fn()
    except cls:
        return
    raise AssertionError("not caught")

def GET(request):
    out = {}
    own = _runtime.load_object("u_7_helper")
    own.state_manager.set("touched", 1)
    out["own_state"] = own.state_manager.get_all()
    system = _runtime.load_object("tools_whoami")
    for name, fn in {
        "system_state": lambda: system.state_manager.set("x", 1),
        "system_files": lambda: system.file_manager.put("x", b"x"),
        "system_logs": lambda: system.logger.get_logs(),
        "other_user": lambda: _runtime.load_object("u_8_secret"),
        "other_user_padded": lambda: _runtime.load_object("u_08_secret"),
        "missing_other_user": lambda: _runtime.load_object("u_8_nothere"),
        "path": lambda: _runtime.load_object("../users/8/secret"),
        "files_dir": lambda: _files.files_dir,
        "traversal": lambda: _files.get("../../state/u_8_secret/state.tsv"),
        "traversal_is_value_error": lambda: _catch(ValueError, lambda: _files.get("../x")),
        "after_set": lambda: _state_manager.update({"a": 1}, after_set=lambda s: []),
    }.items():
        try:
            fn()
            out[name] = "ALLOWED"
        except Exception as exc:
            out[name] = type(exc).__name__
    return out
"""


def test_cross_user_and_system_helper_access_is_refused(tmp_path, monkeypatch, unsafe_dev):
    data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_helper", HELPER)
    write_object(root, "u_8_secret", "def GET(request):\n    return {}\n")
    write_object(root, "tools_whoami", WHOAMI)
    write_object(root, "u_7_cross", CROSS)
    result = run(root, "u_7_cross")
    assert result.ok, result.error
    out = result.result
    assert out.pop("own_state") == {"touched": 1}
    assert out == {
        "system_state": "PermissionError",
        "system_files": "PermissionError",
        "system_logs": "PermissionError",
        "other_user": "CompositionDeniedError",
        "other_user_padded": "CompositionDeniedError",
        "missing_other_user": "CompositionDeniedError",
        "path": "CompositionNotFoundError",
        "files_dir": "PermissionError",
        "traversal": "InvalidObjectFilenameError",
        "traversal_is_value_error": "ALLOWED",
        "after_set": "TypeError",
    }
    assert not (data_dir / "state" / "tools_whoami").exists()


def test_a_system_object_loading_a_user_object_still_sandboxes_it(tmp_path, monkeypatch, unsafe_dev):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_who", IDENTITY_PROBE)
    write_object(root, "tools_caller", "def GET(request):\n    return _runtime.load_object('u_7_who').execute('GET', {})\n")
    result = run(root, "tools_caller")
    assert result.ok, result.error
    assert result.result["pid"] != os.getpid()


def test_nested_user_calls_still_hit_the_depth_limit(tmp_path, monkeypatch, unsafe_dev):
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_loop", "def GET(request):\n    return _runtime.load_object('u_7_loop').execute('GET', {})\n")
    result = run(root, "u_7_loop")
    assert not result.ok
    assert "CompositionDepthError" in result.error.message or result.error.type == "CompositionDepthError"


def test_admin_capabilities_report_whether_user_code_can_run(tmp_path, monkeypatch):
    """An operator reads one field to learn why user objects return 503."""
    from test_object_server import auth_headers, enable_admin_token, request

    configure(monkeypatch, tmp_path)
    enable_admin_token(monkeypatch)
    monkeypatch.setattr(object_sandbox, "launcher_info", lambda: dict(FAKE_LAUNCHER))
    monkeypatch.setattr(object_sandbox, "landlock_abi", lambda: 0)
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    status, _headers, body = request("/admin/status", headers=auth_headers())
    assert status == 200
    report = body["capabilities"]["user_code_isolation"]
    assert report["available"] is False and "Landlock" in report["reason"]
    assert report["uid_separation"] is True and "udp" in report


# --- what a customer sees when their own code fails --------------------------

_BOOM_SOURCE = (
    "def helper(x):\n"
    "    return 1 / x\n"
    "\n"
    "def GET(request):\n"
    "    return helper(0)\n"
)


def test_user_object_error_shows_only_their_own_frames(monkeypatch, tmp_path):
    from runtime_modes import configure, run_object, write_object

    _, root = configure(monkeypatch, tmp_path)
    path = write_object(root, "u_1_boom", _BOOM_SOURCE)
    result = run_object("spawn", root, "u_1_boom")
    assert result.ok is False
    message = result.error.message
    assert "ZeroDivisionError: division by zero" in message
    # their own frames, with their own line numbers, by file name only
    assert 'File "boom.py", line 5, in GET' in message
    assert 'File "boom.py", line 2, in helper' in message
    assert "return 1 / x" in message
    # nothing of the server: no paths, no server modules
    for leak in (str(tmp_path), str(path.parent), "object_sandbox", "python_object_runtime", ".py\", line", "site-packages"):
        if leak == ".py\", line":
            continue
        assert leak not in message, leak
    assert str(root) not in result.error.traceback
    assert "object_sandbox" not in result.error.traceback


def test_user_object_syntax_error_does_not_leak_the_path(monkeypatch, tmp_path):
    from runtime_modes import configure, run_object, write_object

    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_1_bad", "def GET(request:\n    return 1\n")
    result = run_object("spawn", root, "u_1_bad")
    assert result.ok is False
    assert "SyntaxError" in result.error.message
    assert str(tmp_path) not in result.error.message
    assert "object_sandbox" not in result.error.message


def test_system_object_error_keeps_full_traceback(monkeypatch, tmp_path):
    from runtime_modes import configure, run_object, write_object

    _, root = configure(monkeypatch, tmp_path)
    write_object(root, "system_boom", _BOOM_SOURCE)
    result = run_object("in_process", root, "system_boom")
    assert result.ok is False
    assert "python_object_runtime" in result.error.message
    assert "system/boom.py" in result.error.message


# -- the worker leaves as soon as it has answered ----------------------------------

LATE_WRITER = """
import atexit, os, time

def _late():
    fd = object.__getattribute__(_state_manager, "_channel").write_fd
    os.write(fd, b"LATE")
    time.sleep(5)

def GET(request):
    atexit.register(_late)
    return {"answered": True}
"""


def _raw_worker():
    import subprocess

    return subprocess.Popen(
        [sys.executable, "-I", "-B", object_sandbox.__file__, "--worker"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env=object_sandbox.scrubbed_env(), cwd="/", bufsize=0,
    )


def _read_frame(stream):
    header = stream.read(4)
    (length,) = object_sandbox._LENGTH.unpack(header)
    return json.loads(stream.read(length))


class _FakeWorker:
    """Stands in for a launched spare: construction can be held up."""

    gate = None
    made: list = []
    started: list = []  # one entry per construction begun, including any held at the gate

    def __init__(self, config, launched=False):
        _FakeWorker.started.append(None)
        if _FakeWorker.gate is not None:
            assert _FakeWorker.gate.wait(10)
        self.config_key = json.dumps(config, sort_keys=True)
        self.killed = False
        _FakeWorker.made.append(self)

    def alive(self):
        return not self.killed

    def kill(self):
        self.killed = True


def _fake_pool(monkeypatch, size):
    import threading

    monkeypatch.setenv(object_sandbox.POOL_SIZE_ENV, str(size))
    monkeypatch.setattr(object_sandbox, "_Worker", _FakeWorker)
    monkeypatch.setattr(object_sandbox, "_boot_config", lambda: {"t": "boot", "separated": True})
    _FakeWorker.made = []
    _FakeWorker.started = []
    _FakeWorker.gate = threading.Event()
    return object_sandbox._SandboxPool()


def _wait_for(predicate, seconds=5.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def test_spares_refill_off_the_request_path(monkeypatch):
    """Taking a spare never waits for its replacement to start (a launcher
    round trip): the refill happens on a background thread."""
    pool = _fake_pool(monkeypatch, 2)
    _FakeWorker.gate.set()
    first = pool.acquire()  # cold: starts its own worker, then refills in the background
    assert _wait_for(lambda: len(pool._idle) == 2)
    _FakeWorker.gate.clear()  # every further start now blocks
    started = time.monotonic()
    second = pool.acquire()
    assert time.monotonic() - started < 1
    assert second is not first and second in _FakeWorker.made
    assert len(pool._idle) == 1
    _FakeWorker.gate.set()
    assert _wait_for(lambda: len(pool._idle) == 2)
    pool.shutdown()


def test_a_refill_in_flight_at_shutdown_leaves_no_spare_behind(monkeypatch):
    pool = _fake_pool(monkeypatch, 1)
    _FakeWorker.gate.set()
    pool.acquire()
    assert _wait_for(lambda: len(pool._idle) == 1)
    _FakeWorker.gate.clear()
    pool.acquire()
    # Wait until the refill thread really is blocked starting a spare: it is a
    # new thread, and shutting down before it first looked at the pool made it
    # return without starting one (a GIL build usually ran it at once; a
    # free-threaded one lets the test thread race ahead).
    assert _wait_for(lambda: len(_FakeWorker.started) == 3)
    pool.shutdown()
    _FakeWorker.gate.set()
    assert _wait_for(lambda: all(w.killed for w in _FakeWorker.made[2:]) and len(_FakeWorker.made) == 3)
    assert pool._idle == []


class _PausingLock:
    """The pool's lock, except that the refill thread is held back just before
    its ``pause_at``-th hold until the test lets it go."""

    def __init__(self, pause_at):
        import threading

        self._inner = threading.Lock()
        self._pause_at = pause_at
        self._holds = 0
        self.release = threading.Event()

    def __enter__(self):
        import threading

        if threading.current_thread().name == "dbbasic-sandbox-refill":
            self._holds += 1
            if self._holds == self._pause_at:
                self.release.wait(5)
        self._inner.acquire()

    def __exit__(self, *exc):
        self._inner.release()


def test_a_spare_taken_just_as_the_refill_finishes_is_still_replaced(monkeypatch):
    """The refill thread decided it was done (the pool was full) and had not
    yet cleared its "refilling" flag when a request took the spare: that
    request saw a refill "still running", started none, and the pool stayed
    empty until a later request paid for a cold start. On a free-threaded
    build the window is hit often enough to have failed CI (the test above)."""
    import threading

    pool = _fake_pool(monkeypatch, 1)
    _FakeWorker.gate.set()
    pausing = _PausingLock(pause_at=4)  # holds: top of the loop, append, top again (done), flag cleared
    pool._lock = pausing
    decided = threading.Event()
    target = pool._target_size

    def sized():
        if threading.current_thread().name == "dbbasic-sandbox-refill" and pool._idle:
            decided.set()  # the refill thread is looking at a full pool: it stops
        return target()

    pool._target_size = sized
    pool.acquire()  # cold start; the refill thread then fills the pool and stops
    assert decided.wait(5)
    pool.acquire()  # takes that spare, in the window before the flag is cleared
    pausing.release.set()
    assert _wait_for(lambda: len(pool._idle) == 1), "the spare taken was never replaced"
    pool.shutdown()


def _boot_and_run(source, object_id="u_7_probe", memory=512 * 1024 * 1024):
    proc = _raw_worker()
    try:
        limits = {"cpu": 10, "as": memory, "nofile": 32}
        proc.stdin.write(object_sandbox._encode({"t": "boot", "mode": object_sandbox.UNSAFE_DEV, "limits": limits}))
        assert _read_frame(proc.stdout)["t"] == "ready"
        proc.stdin.write(object_sandbox._encode({
            "t": "run", "object_id": object_id, "method": "GET", "path": "probe.py",
            "payload": {}, "source": source,
        }))
        return proc, _read_frame(proc.stdout)
    except BaseException:
        proc.kill()
        proc.wait()
        raise


def test_worker_boot_does_not_import_traceback():
    """Every worker boot used to import ``traceback`` (with ``_colorize``,
    ~9 ms on Python 3.14) for a function only a failing object needs."""
    proc, result = _boot_and_run(
        "import sys\ndef GET(request):\n    return sorted(m for m in ('traceback', '_colorize') if m in sys.modules)\n")
    proc.kill()
    proc.wait()
    assert result["ok"] is True and result["result"] == []


LINUX_ONLY_RLIMIT_AS = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="RLIMIT_AS is only set on Linux")


@LINUX_ONLY_RLIMIT_AS
def test_the_memory_cap_leaves_room_for_ordinary_work_and_still_stops_a_runaway():
    """A 128 MiB cap: ordinary allocations and a walk over every object (which
    needs libc to grow its heap) work, and a 3 GiB allocation is a clean
    MemoryError. On a free-threaded build the interpreter has reserved ~1 GiB
    before the cap is set, so an absolute 128 MiB cap broke the first of
    these (see ``_address_space_limit``)."""
    source = textwrap.dedent("""
        import gc
        def GET(request):
            out = {"objects": len(gc.get_objects()) > 0, "modest": len(bytearray(32 * 1024 * 1024)) > 0}
            try:
                bytearray(3 * 1024 * 1024 * 1024)
                out["runaway"] = "allocated"
            except MemoryError:
                out["runaway"] = "MemoryError"
            return out
    """)
    proc, result = _boot_and_run(source, memory=128 * 1024 * 1024)
    proc.kill()
    proc.wait()
    assert result["ok"] is True, result
    assert result["result"] == {"objects": True, "modest": True, "runaway": "MemoryError"}


def test_the_address_space_cap_is_absolute_except_on_a_free_threaded_build(monkeypatch):
    cap = 512 * 1024 * 1024
    monkeypatch.setattr(sys, "abiflags", "", raising=False)
    assert object_sandbox._address_space_limit(cap) == cap
    monkeypatch.setattr(sys, "abiflags", "d", raising=False)  # a debug build is not free-threaded
    assert object_sandbox._address_space_limit(cap) == cap


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/self/statm")
def test_on_a_free_threaded_build_the_cap_is_counted_on_top_of_the_interpreters_own(monkeypatch):
    cap = 512 * 1024 * 1024
    monkeypatch.setattr(sys, "abiflags", "t", raising=False)
    with open("/proc/self/statm") as handle:
        held = int(handle.read().split()[0]) * os.sysconf("SC_PAGE_SIZE")
    limit = object_sandbox._address_space_limit(cap)
    assert cap + held // 2 < limit < cap + held * 2  # about what the interpreter holds right now
    monkeypatch.setattr(os, "sysconf", lambda name: (_ for _ in ()).throw(OSError("no sysconf")))
    assert object_sandbox._address_space_limit(cap) == cap  # unreadable: the absolute cap, as before


def test_nothing_user_code_queued_runs_after_the_result():
    """The worker exits with os._exit right after its result: an atexit
    handler user code registered never runs, so it cannot write after the
    answer or keep the worker busy (interpreter teardown also cost ~3 ms of
    CPU on the core the server was waiting for)."""
    proc = _raw_worker()
    try:
        limits = {"cpu": 10, "as": 512 * 1024 * 1024, "nofile": 32}
        proc.stdin.write(object_sandbox._encode({"t": "boot", "mode": object_sandbox.UNSAFE_DEV, "limits": limits}))
        assert _read_frame(proc.stdout)["t"] == "ready"
        proc.stdin.write(object_sandbox._encode({
            "t": "run", "object_id": "u_7_late", "method": "GET", "path": "late.py",
            "payload": {}, "source": LATE_WRITER,
        }))
        result = _read_frame(proc.stdout)
        assert result["ok"] is True and result["result"] == {"answered": True}
        started = time.monotonic()
        assert proc.wait(timeout=3) == 0
        assert time.monotonic() - started < 2
        assert proc.stdout.read() == b""
    finally:
        proc.kill()
        proc.wait()
