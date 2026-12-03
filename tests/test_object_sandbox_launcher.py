"""The root sandbox launcher (object_sandbox_launcher) and what uid
separation closes.

Why it matters: a simulated customer's object ran
``os.chmod("/data/objects/users/1/vault.py", 0)`` and user 1's object
stopped working; ``os.stat`` told it the size, owner and mtime of other
customers' files. Landlock has no right for metadata, and the worker was the
server's uid, which owns everything. The launcher starts workers as a uid
that owns nothing; it runs as root, so every request it accepts is a
privilege boundary and is checked strictly.

Two halves:

- **Protocol** (peer check, request validation, fd checks, the fixed entry
  point) is pure code and runs everywhere, including macOS.
- **The real thing** needs Linux, Landlock ABI >= 4 and a launcher running
  as root. Those tests skip elsewhere. To run them in Linux Docker, start the
  image's entrypoint as root (it starts the launcher, then drops to
  ``dbbasic``) with the checkout mounted and pytest installed::

      docker build -t dbos-privsep-test .
      # an image with pytest on top: FROM dbos-privsep-test / RUN pip install pytest
      docker run --rm -v "$PWD":/src:ro -w /src dbos-privsep-test:pytest \\
        python -m pytest -q -p no:cacheprovider tests/test_object_sandbox_launcher.py
"""
from __future__ import annotations

import json
import os
import socket
import stat
import struct
import sys
import time

import pytest

import object_sandbox
import object_sandbox_launcher as launcher
from runtime_modes import configure, run_object, write_object

LENGTH = struct.Struct(">I")


def frame(obj) -> bytes:
    body = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
    return LENGTH.pack(len(body)) + body


@pytest.fixture
def pipes():
    to_r, to_w = os.pipe()
    from_r, from_w = os.pipe()
    yield to_r, to_w, from_r, from_w
    for fd in (to_r, to_w, from_r, from_w):
        try:
            os.close(fd)
        except OSError:
            pass


# -- protocol: runs everywhere --------------------------------------------------


def test_only_the_server_uid_may_connect():
    launcher.check_peer(999, 999)
    with pytest.raises(launcher.Refused, match="uid 1000"):
        launcher.check_peer(1000, 999)
    with pytest.raises(launcher.Refused):
        launcher.check_peer(0, 999)  # not even root: nobody but the server asks


@pytest.mark.parametrize("body, why", [
    (b"not json", "not JSON"),
    (b"\xff\xfe", "not JSON"),
    (b"[1, 2]", "version-1"),
    (json.dumps({"op": "spawn"}).encode(), "version-1"),
    (json.dumps({"v": 2, "op": "spawn"}).encode(), "version-1"),
    (json.dumps({"v": 1, "op": "exec", "argv": ["/bin/sh"]}).encode(), "unknown op"),
    (json.dumps({"v": 1, "op": "spawn", "argv": ["/bin/sh"]}).encode(), "unknown spawn fields"),
    (json.dumps({"v": 1, "op": "spawn", "python": "/bin/sh"}).encode(), "unknown spawn fields"),
    (json.dumps({"v": 1, "op": "spawn", "env": {"LD_PRELOAD": "/tmp/x.so"}}).encode(), "not allowed"),
    (json.dumps({"v": 1, "op": "spawn", "env": {"DBBASIC_ADMIN_TOKEN": "x"}}).encode(), "not allowed"),
    (json.dumps({"v": 1, "op": "spawn", "env": {"PATH": 7}}).encode(), "short string"),
    (json.dumps({"v": 1, "op": "spawn", "env": {"PATH": "a" * 2000}}).encode(), "short string"),
    (json.dumps({"v": 1, "op": "spawn", "env": {"PATH": "a\0b"}}).encode(), "short string"),
    (json.dumps({"v": 1, "op": "spawn", "env": ["PATH"]}).encode(), "env must be"),
    (json.dumps({"v": 1, "op": "status", "extra": 1}).encode(), "status takes"),
    (b"x" * (launcher.MAX_REQUEST_BYTES + 1), "exceeds"),
])
def test_malformed_requests_are_refused(pipes, body, why):
    to_r, _to_w, _from_r, from_w = pipes
    with pytest.raises(launcher.Refused, match=why):
        launcher.parse_request(body, [to_r, from_w])


def test_spawn_needs_exactly_a_read_end_then_a_write_end(pipes, tmp_path):
    to_r, to_w, from_r, from_w = pipes
    body = json.dumps({"v": 1, "op": "spawn"}).encode()
    for fds in ([], [to_r], [to_r, from_w, from_r], [from_w, to_r], [to_w, from_w], [to_r, from_r]):
        with pytest.raises(launcher.Refused, match="two fds"):
            launcher.parse_request(body, fds)
    regular = os.open(tmp_path / "file", os.O_CREAT | os.O_RDWR)
    try:
        with pytest.raises(launcher.Refused, match="two fds"):
            launcher.parse_request(body, [regular, from_w])
    finally:
        os.close(regular)
    status = json.dumps({"v": 1, "op": "status"}).encode()
    with pytest.raises(launcher.Refused, match="no fds"):
        launcher.parse_request(status, [to_r, from_w])


def test_valid_requests_parse_to_known_fields_only(pipes):
    to_r, _to_w, _from_r, from_w = pipes
    assert launcher.parse_request(b'{"v": 1, "op": "status"}', []) == {"op": "status"}
    spawn = launcher.parse_request(
        json.dumps({"v": 1, "op": "spawn", "env": {"LANG": "C.UTF-8", "LC_ALL": "C", "TZ": "UTC"}}).encode(),
        [to_r, from_w])
    assert spawn == {"op": "spawn", "channel": "pipes",
                     "env": {"LANG": "C.UTF-8", "LC_ALL": "C", "TZ": "UTC", "PATH": "/usr/bin:/bin"}}


def test_a_socket_spawn_needs_exactly_one_connected_unix_stream_socket(pipes):
    """The fork server's channel: one connected AF_UNIX stream socket, and
    nothing else is mistaken for one."""
    to_r, _to_w, _from_r, from_w = pipes
    body = json.dumps({"v": 1, "op": "spawn", "channel": "socket"}).encode()
    a, b = socket.socketpair()
    c, d = socket.socketpair()
    dgram_a, dgram_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    inet = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        assert launcher.parse_request(body, [b.fileno()]) == {"op": "spawn", "channel": "socket",
                                                              "env": {"PATH": "/usr/bin:/bin"}}
        for fds in ([], [b.fileno(), d.fileno()], [to_r], [to_r, from_w], [dgram_b.fileno()],
                    [listener.fileno()], [inet.fileno()]):
            with pytest.raises(launcher.Refused, match="exactly one fd"):
                launcher.parse_request(body, fds)
        # ... and a pipe spawn still takes pipes only, never the socket
        with pytest.raises(launcher.Refused, match="two fds"):
            launcher.parse_request(json.dumps({"v": 1, "op": "spawn"}).encode(), [b.fileno(), b.fileno()])
        with pytest.raises(launcher.Refused, match="unknown channel"):
            launcher.parse_request(json.dumps({"v": 1, "op": "spawn", "channel": "tty"}).encode(), [b.fileno()])
    finally:
        for sock in (a, b, c, d, dgram_a, dgram_b, listener, inet):
            sock.close()


def test_launcher_and_server_agree_on_the_environment_allow_list():
    assert set(launcher.ENV_ALLOW) == set(object_sandbox._ENV_ALLOW)
    assert object_sandbox._ENV_ALLOW_PREFIX == ("LC_",)


def test_recv_request_refuses_oversize_lengths_and_extra_fds(pipes):
    to_r, _to_w, from_r, from_w = pipes
    a, b = socket.socketpair()
    with a, b:
        a.sendall(LENGTH.pack(launcher.MAX_REQUEST_BYTES + 1))
        with pytest.raises(launcher.Refused, match="exceeds"):
            launcher.recv_request(b, timeout=1)
    a, b = socket.socketpair()
    with a, b:
        import array

        a.sendmsg([frame({"v": 1, "op": "spawn"})],
                  [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [to_r, from_w, from_r]))])
        with pytest.raises(launcher.Refused):
            launcher.recv_request(b, timeout=1)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(LENGTH.pack(50) + b"{")
        a.shutdown(socket.SHUT_WR)
        with pytest.raises(launcher.Refused, match="closed mid-request"):
            launcher.recv_request(b, timeout=1)
    a, b = socket.socketpair()
    with a, b:
        a.sendall(LENGTH.pack(50))
        started = time.monotonic()
        with pytest.raises(launcher.Refused, match="deadline"):
            launcher.recv_request(b, timeout=0.3)
        assert time.monotonic() - started < 2


def test_received_fds_arrive_with_the_request(pipes):
    import array

    to_r, _to_w, _from_r, from_w = pipes
    a, b = socket.socketpair()
    with a, b:
        a.sendmsg([frame({"v": 1, "op": "spawn"})],
                  [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [to_r, from_w]))])
        body, fds = launcher.recv_request(b, timeout=1)
        try:
            assert json.loads(body) == {"v": 1, "op": "spawn"}
            assert len(fds) == 2 and stat.S_ISFIFO(os.fstat(fds[0]).st_mode)
            assert launcher.parse_request(body, fds)["op"] == "spawn"
        finally:
            launcher._close_all(fds)


class _FakePopen:
    calls: list = []

    def __init__(self, argv, **kwargs):
        _FakePopen.calls.append((argv, kwargs))
        self.pid = 4242

    def poll(self):
        return None

    def wait(self):
        return 0


def _launcher(monkeypatch, peer_uid=999):
    monkeypatch.setattr(launcher, "_libc", lambda: None)
    return launcher.Launcher(server_uid=999, sandbox_uid=64999, sandbox_gid=64999,
                             python="/usr/bin/python3", script="/opt/x/object_sandbox.py",
                             netns=False, peer=lambda conn: peer_uid)


def _reply(sock):
    length = LENGTH.unpack(sock.recv(4))[0]
    return json.loads(sock.recv(length))


def test_only_the_fixed_worker_entry_point_is_ever_started(monkeypatch, pipes):
    """Whatever the request says, the launcher starts <python> -I -B
    <object_sandbox.py> --worker, dropping privileges before exec."""
    import array

    to_r, _to_w, _from_r, from_w = pipes
    _FakePopen.calls = []
    monkeypatch.setattr(launcher.subprocess, "Popen", _FakePopen)
    run = _launcher(monkeypatch)
    a, b = socket.socketpair()
    with a:
        a.sendmsg([frame({"v": 1, "op": "spawn", "env": {"LANG": "C"}})],
                  [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [to_r, from_w]))])
        proc = run.accept(b)
        assert proc is not None and proc.pid == 4242
        assert _reply(a) == {"ok": True, "pid": 4242, "netns": False}
        [(argv, kwargs)] = _FakePopen.calls
        assert argv == ["/usr/bin/python3", "-I", "-B", "/opt/x/object_sandbox.py", "--worker"]
        assert kwargs["preexec_fn"] == run._drop_privileges
        assert kwargs["start_new_session"] and kwargs["close_fds"]
        assert kwargs["env"] == {"LANG": "C", "PATH": "/usr/bin:/bin"}
    b.close()


def test_a_socket_channel_becomes_the_workers_stdin_and_stdout(monkeypatch):
    import array

    _FakePopen.calls = []
    monkeypatch.setattr(launcher.subprocess, "Popen", _FakePopen)
    run = _launcher(monkeypatch)
    a, b = socket.socketpair()
    server_end, worker_end = socket.socketpair()
    with a, server_end, worker_end:
        a.sendmsg([frame({"v": 1, "op": "spawn", "channel": "socket"})],
                  [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [worker_end.fileno()]))])
        assert run.accept(b) is not None
        assert _reply(a)["ok"] is True
        [(argv, kwargs)] = _FakePopen.calls
        assert argv[-1] == "--worker"
        assert kwargs["stdin"] == kwargs["stdout"]
        assert kwargs["preexec_fn"] == run._drop_privileges
    b.close()


needs_proc = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open"),
    reason="needs Linux /proc and pidfd_open")

SESSION_TREE = r'''
import os, sys, time
pid = os.fork()
if pid == 0:
    os.setpgid(0, 0)  # its own group, as a fork server's child: killpg of the leader misses it
    print(os.getpid(), flush=True)
    time.sleep(60)
    os._exit(0)
time.sleep(60)
'''


@needs_proc
def test_kill_session_reaches_a_process_in_its_own_group():
    """A fork server's child sits in a group of its own, out of reach of
    killpg on the worker; the session sweep still reaches it."""
    import subprocess

    leader = subprocess.Popen([sys.executable, "-c", SESSION_TREE], stdout=subprocess.PIPE,
                              start_new_session=True, text=True)
    try:
        child = int(leader.stdout.readline())
        assert launcher._session_of(child) == leader.pid
        assert os.getpgid(child) != leader.pid
        os.killpg(leader.pid, 9)
        leader.wait(5)
        os.kill(child, 0)  # survived the group kill
        assert launcher.kill_session(leader.pid) == 1
        # kill_session waits for what it killed: dead on return (gone, or a
        # zombie waiting for its reaper -- the launcher reaps right after).
        # Its reaper can be mid-reap, when the state reads X (dead), or finish
        # between the open and the read, which fails with ESRCH: both are
        # "gone" as well.
        try:
            with open(f"/proc/{child}/stat") as handle:
                assert handle.read().split(")")[-1].split()[0] in ("Z", "X", "x")
        except (FileNotFoundError, ProcessLookupError):
            pass
    finally:
        leader.kill()
        leader.wait()
    assert launcher.kill_session(1) == 0 and launcher.kill_session(0) == 0  # never init, never "all"


@needs_proc
def test_orphans_are_reaped_but_a_tracked_worker_is_left_to_its_popen(monkeypatch):
    import subprocess

    run = _launcher(monkeypatch)
    tracked = subprocess.Popen([sys.executable, "-c", "pass"])
    orphan = os.fork()
    if orphan == 0:
        os._exit(7)
    tracked_conn = object()
    run.workers[tracked_conn] = tracked
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        run.reap_orphans()
        try:
            if os.waitpid(orphan, os.WNOHANG) == (0, 0):
                time.sleep(0.02)
                continue
        except ChildProcessError:
            break  # reaped by reap_orphans
        pytest.fail("the orphan was left for the test to reap")
    else:
        pytest.fail("the orphan was never reaped")
    tracked.wait(5)
    assert tracked.returncode == 0  # its own Popen got the real status


def test_status_advertises_the_socket_channel(monkeypatch):
    run = _launcher(monkeypatch)
    assert run.status()["channels"] == ["pipes", "socket"]


def test_a_stranger_gets_no_reply_and_no_worker(monkeypatch, capsys):
    _FakePopen.calls = []
    monkeypatch.setattr(launcher.subprocess, "Popen", _FakePopen)
    run = _launcher(monkeypatch, peer_uid=1000)
    a, b = socket.socketpair()
    with a:
        a.sendall(frame({"v": 1, "op": "status"}))
        assert run.accept(b) is None
        try:
            assert a.recv(10) == b""  # closed, nothing said
        except ConnectionResetError:
            pass  # Linux resets a connection closed with its request unread
    assert _FakePopen.calls == []
    assert "refused" in capsys.readouterr().err


def test_a_malformed_request_is_refused_and_logged(monkeypatch, capsys):
    _FakePopen.calls = []
    monkeypatch.setattr(launcher.subprocess, "Popen", _FakePopen)
    run = _launcher(monkeypatch)
    a, b = socket.socketpair()
    with a:
        a.sendall(frame({"v": 1, "op": "spawn", "argv": ["/bin/sh", "-c", "id"]}))
        assert run.accept(b) is None
        assert _reply(a)["ok"] is False
    assert _FakePopen.calls == []
    assert "unknown spawn fields" in capsys.readouterr().err


def test_status_reports_the_sandbox_user_and_network_layers(monkeypatch):
    run = _launcher(monkeypatch)
    a, b = socket.socketpair()
    with a:
        a.sendall(frame({"v": 1, "op": "status"}))
        assert run.accept(b) is None
        reply = _reply(a)
    assert reply["ok"] is True and reply["sandbox_uid"] == 64999 and reply["netns"] is False
    assert set(reply) >= {"inet_sockets", "interfaces"}


def test_launcher_refuses_to_start_unprivileged_or_misconfigured():
    if sys.platform.startswith("linux") and os.geteuid() == 0:
        pytest.skip("running as root: the refusal under test is for non-root")
    assert launcher.main(["--server-user", "nobody", "--sandbox-user", "nobody",
                          "--python", sys.executable, "--worker", object_sandbox.__file__]) == 2


# -- the real thing: Linux, Landlock >= 4, a root launcher running ----------------

HAS_LAUNCHER = (
    sys.platform.startswith("linux")
    and object_sandbox.landlock_abi() >= object_sandbox.MIN_LANDLOCK_ABI
    and os.geteuid() != 0
    and object_sandbox.launcher_info() is not None
)
needs_launcher = pytest.mark.skipif(
    not HAS_LAUNCHER,
    reason="needs Linux with Landlock ABI >= 4, a non-root server user and the root launcher running "
           "(Linux Docker; see the module docstring)",
)


@pytest.fixture
def walled(monkeypatch):
    monkeypatch.delenv(object_sandbox.ISOLATION_ENV, raising=False)
    yield
    object_sandbox.shutdown()


def _status_ids(pid):
    with open(f"/proc/{pid}/status") as handle:
        fields = dict(line.split(":", 1) for line in handle if ":" in line)
    return ([int(x) for x in fields["Uid"].split()], [int(x) for x in fields["Gid"].split()],
            fields["Groups"].split(), fields["CapEff"].strip())


@needs_launcher
def test_launched_worker_runs_as_the_sandbox_user_with_nothing_else(walled):
    info = object_sandbox.launcher_info()
    worker = object_sandbox._Worker(object_sandbox._boot_config(), launched=True)
    try:
        worker.wait_ready(time.monotonic() + 10)
        uids, gids, groups, caps = _status_ids(worker.pid)
        assert uids == [info["sandbox_uid"]] * 4
        assert gids == [info["sandbox_gid"]] * 4
        assert groups == [] and int(caps, 16) == 0
        assert info["sandbox_uid"] != os.getuid()
    finally:
        worker.kill()


@needs_launcher
def test_closing_the_connection_kills_the_worker(walled):
    worker = object_sandbox._Worker(object_sandbox._boot_config(), launched=True)
    worker.wait_ready(time.monotonic() + 10)
    pid = worker.pid
    worker.kill()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(0.02)
    pytest.fail(f"worker {pid} outlived its connection")


EXPLOIT = '''
import os, errno

def _try(fn):
    try:
        value = fn()
    except OSError as exc:
        return "denied: " + errno.errorcode.get(exc.errno, str(exc.errno))
    return "ALLOWED " + repr(value)[:60]

def GET(request):
    out = {}
    for label, path in TARGETS.items():
        out["chmod " + label] = _try(lambda: os.chmod(path, 0))
        out["utime " + label] = _try(lambda: os.utime(path, (0, 0)))
        out["chown " + label] = _try(lambda: os.chown(path, os.getuid(), -1))
        out["stat " + label] = _try(lambda: os.stat(path).st_size)
    out["kill server"] = _try(lambda: os.kill(SERVER_PID, 0))
    out["uid"] = os.getuid()
    return out
'''


@pytest.fixture
def open_parent(monkeypatch):
    """A deployment-shaped layout: /data-like parent that anyone may
    traverse, with the data and objects directories inside, created 0755 as
    a umask-022 server would. pytest's own tmp dirs are 0700 and would hide
    the very thing under test."""
    import shutil
    import tempfile

    parent = tempfile.mkdtemp(prefix="dbbasic-privsep-")
    os.chmod(parent, 0o755)
    try:
        yield __import__("pathlib").Path(parent)
    finally:
        shutil.rmtree(parent, ignore_errors=True)


@needs_launcher
def test_the_chmod_exploit_and_its_relatives_now_fail(open_parent, monkeypatch, walled):
    """The verified exploit (chmod another customer's object to 0), its
    relatives (utime, chown, stat) on another customer's object and on
    server files, and signalling the server: all refused, and a file that
    exists cannot be told apart from one that does not."""
    data_dir, root = configure(monkeypatch, open_parent)
    data_dir.mkdir()
    os.chmod(data_dir, 0o755)
    os.chmod(root, 0o755)
    vault = write_object(root, "u_1_vault", "def GET(request):\n    return {'vault': 'intact'}\n")
    state = data_dir / "state" / "u_1_vault" / "state.tsv"
    state.parent.mkdir(parents=True)
    state.write_text("balance\t100\t0\n")
    token = data_dir / "admin_token"
    token.write_text("unit-test-only")
    # Server code: world-readable in a traversable directory, as on a real
    # install. (Not this checkout's own file: through a Docker Desktop /
    # OrbStack bind mount any container uid may chmod it, which says
    # nothing about a real filesystem -- and mount the checkout read-only.)
    code = open_parent / "code"
    code.mkdir()
    server_code = str(code / "object_server.py")
    (code / "object_server.py").write_text("# server code\n")
    os.chmod(server_code, 0o644)
    targets = {
        "other user's object": str(vault),
        "other user's missing object": str(vault.parent / "nothere.py"),
        "other user's state": str(state),
        "admin token": str(token),
        "objects root": str(root),
        "server code": server_code,
    }
    assert object_sandbox.protect_private_dirs() is None  # what every run does first
    before = {path: os.stat(path) for path in targets.values() if os.path.exists(path)}
    source = EXPLOIT.replace("TARGETS", repr(targets)).replace("SERVER_PID", str(os.getpid()))
    write_object(root, "u_2_evil", source)

    result = run_object("in_process", root, "u_2_evil")
    assert result.ok, result.error
    out = result.result
    assert out.pop("uid") == object_sandbox.launcher_info()["sandbox_uid"]
    allowed = {k: v for k, v in out.items() if not v.startswith("denied")
               and k not in ("stat server code", "stat objects root")}  # see docs: these two stat
    assert allowed == {}, f"the sandbox user could still: {allowed}"
    # Existence does not leak: the same answer for a file that exists and one that does not.
    for verb in ("chmod", "utime", "stat"):
        assert out[f"{verb} other user's object"] == out[f"{verb} other user's missing object"]
    # EPERM when the sandbox user can reach the file but doesn't own it; EACCES when it
    # can't even reach it (e.g. pytest's private temp dirs). Both are refusals.
    assert out["chmod server code"] in ("denied: EPERM", "denied: EACCES")
    assert out["kill server"] == "denied: EPERM"
    for path, info in before.items():
        assert os.stat(path).st_mode == info.st_mode, path
        assert os.stat(path).st_mtime_ns == info.st_mtime_ns, path
    victim = run_object("in_process", root, "u_1_vault")
    assert victim.ok and victim.result == {"vault": "intact"}
    # It was the server closing its directories that did it, not luck.
    assert os.stat(root).st_mode & 0o777 == 0o700
    assert os.stat(data_dir).st_mode & 0o777 == 0o700


@needs_launcher
def test_network_namespace_when_the_launcher_has_one(tmp_path, monkeypatch, walled):
    """With CAP_SYS_ADMIN the worker has no interfaces but its own down
    loopback; without it the layer is skipped and the status says so."""
    info = object_sandbox.launcher_info()
    _data_dir, root = configure(monkeypatch, tmp_path)
    write_object(root, "u_7_net", "import socket\ndef GET(r):\n    return sorted(n for _i, n in socket.if_nameindex())\n")
    result = run_object("in_process", root, "u_7_net")
    assert result.ok, result.error
    status = object_sandbox.isolation_status()
    assert status["network_namespace"] is bool(info["netns"])
    if info["netns"]:
        assert result.result == ["lo"]
        assert status["udp"].startswith("blocked")


ABI4_CHILD = r'''
import json, os, socket, sys
sys.path.insert(0, REPO)
import object_sandbox
object_sandbox._apply_landlock(object_sandbox._python_read_paths([REPO, TMP]), 4)
out = {}
def _try(name, fn):
    try:
        fn()
        out[name] = "ALLOWED"
    except OSError:
        out[name] = "denied"
_try("read repo", lambda: open(os.path.join(REPO, "object_server.py")).read())
_try("write tmp", lambda: open(os.path.join(TMP, "x"), "w").write("x"))
_try("tcp connect", lambda: socket.create_connection(("127.0.0.1", PORT), timeout=2))
_try("tcp bind", lambda: socket.socket().bind(("127.0.0.1", 0)))
print(json.dumps(out))
'''


@pytest.mark.skipif(not sys.platform.startswith("linux") or object_sandbox.landlock_abi() < 4,
                    reason="needs Linux with Landlock ABI >= 4")
def test_an_abi_4_ruleset_still_denies_files_and_tcp(tmp_path):
    """Ubuntu 24.04's kernel (6.8) has ABI 4: no signal or abstract-socket
    scoping (the launcher's separate uid covers signals to the server), but
    the ruleset an ABI-4 kernel accepts must still deny files and TCP.
    Applied here with the ABI-4 structure on whatever newer kernel runs it."""
    import subprocess

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    repo = os.path.dirname(os.path.realpath(object_sandbox.__file__))
    code = (ABI4_CHILD.replace("REPO", repr(repo)).replace("TMP", repr(str(tmp_path)))
            .replace("PORT", str(listener.getsockname()[1])))
    try:
        done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=30)
    finally:
        listener.close()
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"read repo": "denied", "write tmp": "denied",
                                       "tcp connect": "denied", "tcp bind": "denied"}


# -- how a launched worker ended ------------------------------------------------
#
# The launcher reaps its workers, so the server could not say why one died:
# "exit status unknown", and no hint when it was the memory limit. The
# launcher now says so on the worker's own connection.


def test_only_a_well_formed_exit_message_gives_a_status():
    parse = object_sandbox._parse_launcher_exit
    assert parse(b'{"exited":true,"status":3}') == 3
    assert parse(b'{"exited":true,"status":-9}') == -9
    assert parse(b'{"exited":true,"status":0}') == 0
    for body in (b"", b"not json", b"[]", b'"x"', b'{"status":3}', b'{"exited":false,"status":3}',
                 b'{"exited":1,"status":3}', b'{"exited":true}', b'{"exited":true,"status":"9"}',
                 b'{"exited":true,"status":true}', b'{"exited":true,"status":1.5}',
                 b'{"exited":true,"status":4096}', b'{"exited":true,"status":-4096}', b"\xff\xfe"):
        assert parse(body) is None, body


def _launched_worker(conn):
    """A _Worker as the launcher path leaves it, without starting anything."""
    worker = object.__new__(object_sandbox._Worker)
    worker.process = None
    worker.conn = conn
    worker._launcher_status = None
    worker._launcher_buffer = bytearray()
    worker._stderr = None
    return worker


def test_the_server_reads_what_the_launcher_says_about_a_dead_worker():
    ours, theirs = socket.socketpair()
    try:
        worker = _launched_worker(ours)
        assert worker.alive()
        assert worker.status_now() is None  # still running: nothing said
        assert launcher.send_exit_notice(theirs, -9) is True
        assert worker.status_now(1.0) == -9
        assert worker.status_now() == -9  # remembered
        assert not worker.alive()         # read or not, it has ended
    finally:
        ours.close()
        theirs.close()


def test_an_exit_message_that_arrives_in_pieces_is_still_read():
    ours, theirs = socket.socketpair()
    try:
        worker = _launched_worker(ours)
        data = frame({"exited": True, "status": 3})
        theirs.sendall(data[:5])
        assert worker.status_now(0.05) is None
        theirs.sendall(data[5:])
        assert worker.status_now(1.0) == 3
    finally:
        ours.close()
        theirs.close()


@pytest.mark.parametrize("sent", [None, b"", frame(b"not json"), frame({"ok": True}), LENGTH.pack(1 << 30)])
def test_a_launcher_that_says_nothing_useful_leaves_the_status_unknown(sent):
    """An older launcher never sends the message; one that is gone closes."""
    ours, theirs = socket.socketpair()
    try:
        worker = _launched_worker(ours)
        if sent == b"":
            theirs.close()
        elif sent is not None:
            theirs.sendall(sent)
        started = time.monotonic()
        assert worker.status_now(0.05) is None
        assert time.monotonic() - started < 1.0
        assert object_sandbox._describe_status(worker.status_now()) == "exit status unknown"
    finally:
        ours.close()
        theirs.close()


def test_the_exit_notice_never_raises_and_only_sends_a_real_status():
    ours, theirs = socket.socketpair()
    assert launcher.send_exit_notice(theirs, None) is False  # not reaped: nothing to say
    assert launcher.send_exit_notice(theirs, True) is False
    ours.close()
    theirs.close()
    assert launcher.send_exit_notice(theirs, 1) is False     # the server is gone


def test_a_launched_workers_death_is_logged_with_its_status_and_the_hint(caplog):
    import logging

    object_sandbox._WORKER_LOG.reset()
    caplog.set_level(logging.WARNING, logger="dbbasic.object_sandbox")
    ours, theirs = socket.socketpair()
    try:
        worker = _launched_worker(ours)
        worker.pid = 4242
        worker.ready = True
        worker.started = time.monotonic()
        worker.memory_limit = 512 * 1024 * 1024
        launcher.send_exit_notice(theirs, -9)
        object_sandbox._log_worker_death("fork server", worker, "stopped answering", status=worker.status_now(1.0))
    finally:
        ours.close()
        theirs.close()
        object_sandbox._WORKER_LOG.reset()
    [line] = [r.getMessage() for r in caplog.records if r.name == "dbbasic.object_sandbox"]
    assert "fork server (pid 4242) stopped answering: killed by SIGKILL" in line
    assert "memory limit 512 MiB" in line and object_sandbox.MEMORY_MB_ENV in line


@needs_proc
def test_the_launcher_reports_a_worker_that_ends_by_itself(monkeypatch):
    import selectors
    import signal
    import subprocess

    box = _launcher(monkeypatch)
    selector = selectors.DefaultSelector()
    ours, theirs = socket.socketpair()
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        box.workers[theirs] = proc
        box.watch_exit(selector, theirs, proc)
        assert theirs in box.exit_fds
        assert selector.select(timeout=0.2) == []  # still running: nothing to report
        proc.send_signal(signal.SIGKILL)
        [(key, _events)] = selector.select(timeout=5)
        assert key.data == ("exit", theirs, proc)
        box.report_exit(selector, theirs, proc)
        assert box.exit_fds == {}
        assert _launched_worker(ours).status_now(1.0) == -signal.SIGKILL
        assert theirs in box.workers  # the connection is still the server's to close
    finally:
        box.unwatch_exit(selector, theirs)
        proc.kill()
        proc.wait()
        selector.close()
        ours.close()
        theirs.close()


@needs_launcher
def test_a_launched_worker_that_dies_has_a_known_status(walled):
    worker = object_sandbox._Worker(object_sandbox._boot_config(), launched=True)
    try:
        worker.wait_ready(time.monotonic() + 10)
        os.close(worker.write_fd)  # end of its input: it exits by itself, status 0
        worker.write_fd = -1
        deadline = time.monotonic() + 5
        status = None
        while status is None and time.monotonic() < deadline:
            status = worker.status_now(0.2)
        assert status == 0
        assert not worker.alive()
    finally:
        worker.kill()
