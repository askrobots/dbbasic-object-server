"""The one privileged piece of user-object isolation: it starts sandbox
workers as a dedicated unprivileged OS user, and does nothing else.

Why this exists
---------------
Sandbox workers (object_sandbox.py) used to run as the server's own uid. A
simulated customer then showed what Landlock cannot stop: it has no right
for metadata changes, so ``os.chmod("/data/objects/users/1/vault.py", 0)``
from user 2's object succeeded (the server owns every file, and so did the
worker), user 1's object broke, and ``os.stat`` leaked other customers'
file sizes, owners and mtimes. Same uid also means a worker may signal the
server on kernels without Landlock signal scoping (ABI < 6). The answer is
the old one (OpenSSH's privilege separation): run the untrusted part as a
uid that owns nothing. The server stays unprivileged; this small launcher
runs as root, because only root can switch to another uid.

What it does, all of it
-----------------------
1. Listens on a UNIX socket in a root-owned directory (``root:<server
   group>``, 0750; the socket 0660), so only root and the server's group can
   even reach it, and checks every connection's ``SO_PEERCRED`` uid against
   the server's uid. Anyone else is logged and dropped without a reply.
2. Reads ONE request (length-prefixed JSON, at most 4 KiB, a 2 second
   deadline), with exactly two pipe fds attached (``SCM_RIGHTS``): the read
   end the worker will use as stdin and the write end it will use as stdout.
   Only known fields are accepted (``v``, ``op``, ``env``); env keys come
   from the same allow-list the server's scrubbed environment uses. Anything
   else is refused and logged.
3. Starts the fixed worker entry point -- ``<python> -I -B <object_sandbox.py>
   --worker``, both paths given on THIS process's command line by root's
   configuration, never by the request -- in a new session, with fd 0/1 the
   received pipes and fd 2 ``/dev/null``. Before exec the child: enters a
   fresh network namespace when the launcher has ``CAP_SYS_ADMIN`` (a bare
   VM; Docker's default capabilities lack it, and the layer is then skipped
   and reported), sets ``PR_SET_NO_NEW_PRIVS``, drops to the sandbox user
   (``setgroups([])``, ``setresgid``, ``setresuid``), and proves it cannot get
   back (``setuid(0)`` must fail, all three uids/gids must match, no groups,
   no capabilities), then asks to be killed if the launcher dies. Any
   failure there aborts the spawn.
4. Replies ``{"ok": true, "pid": N, "netns": bool}`` and keeps the
   connection open. The connection IS the worker's lifetime: when the server
   closes it (or sends anything, or dies), the launcher SIGKILLs the
   worker's process group and reaps it. The server cannot signal a process
   of another uid, so killing is the launcher's job.

The worker then boots exactly as before (rlimits, Landlock, the pipe
protocol); the launcher never sees user code or the protocol.

Why these choices
-----------------
- **The server passes its own pipe fds** rather than the launcher creating
  pipes and sending fds back: one message each way, and the launcher never
  holds a data channel to the worker.
- **One connection per worker** instead of a pid-based "kill" request: a
  pid can be reused, a connection cannot, and a server that dies takes all
  of its workers with it.
- **Single-threaded selector loop**: no threads, so forking is safe; a spawn
  is a fork + exec (about a millisecond).
- **Nothing root executes is writable by the server**: deployments run this
  file and the interpreter from root-owned copies (``python -I -S``), since a
  launcher the server could edit would be root code the server controls.
  The worker script and its interpreter may be server-owned: they run as
  the sandbox user, which has less than the server already has.

Linux only, stdlib only, run as root. ``--status`` style information is
answered on the socket (``{"v": 1, "op": "status"}``) so the server can
report uid separation and network isolation honestly.
"""
from __future__ import annotations

import argparse
import array
import json
import os
import pwd
import re
import selectors
import signal
import socket
import stat
import struct
import subprocess
import sys
import time

PROTOCOL_VERSION = 1
DEFAULT_SOCKET = "/run/dbbasic-sandbox/launcher.sock"
MAX_REQUEST_BYTES = 4096
REQUEST_TIMEOUT_SECONDS = 2.0
MAX_WORKERS = 256
_LENGTH = struct.Struct(">I")
_CLONE_NEWNET = 0x40000000
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_PDEATHSIG = 1

# Must match object_sandbox._ENV_ALLOW / _ENV_ALLOW_PREFIX (a test checks).
ENV_ALLOW = ("PATH", "LANG", "TZ", "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE")
_LC_KEY = re.compile(r"LC_[A-Z]{1,20}")
MAX_ENV_ITEMS = 32
MAX_ENV_VALUE = 1024


class Refused(Exception):
    """A request (or peer) this launcher will not serve."""


def log(message: str) -> None:
    print(f"[dbbasic-sandbox-launcher] {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Request validation (pure; unit-tested everywhere)
# ---------------------------------------------------------------------------


def check_peer(peer_uid: int, server_uid: int) -> None:
    if peer_uid != server_uid:
        raise Refused(f"connection from uid {peer_uid}, not the server's uid {server_uid}")


def _validate_env(env) -> dict[str, str]:
    if not isinstance(env, dict) or len(env) > MAX_ENV_ITEMS:
        raise Refused("env must be an object of at most 32 items")
    clean = {}
    for key, value in env.items():
        if not isinstance(key, str) or not (key in ENV_ALLOW or _LC_KEY.fullmatch(key)):
            raise Refused(f"env key {str(key)[:40]!r} is not allowed")
        if not isinstance(value, str) or len(value) > MAX_ENV_VALUE or "\0" in value:
            raise Refused(f"env value for {key} is not a short string")
        clean[key] = value
    clean.setdefault("PATH", "/usr/bin:/bin")
    return clean


def _is_pipe_end(fd: int, writable: bool) -> bool:
    import fcntl

    try:
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
        mode = fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE
    except OSError:
        return False
    return mode == (os.O_WRONLY if writable else os.O_RDONLY)


def parse_request(body: bytes, fds: list[int]) -> dict:
    """Validate one request. ``spawn`` needs exactly [read end, write end] of
    two pipes; ``status`` takes no fds. Anything else is ``Refused``."""
    if len(body) > MAX_REQUEST_BYTES:
        raise Refused(f"request of {len(body)} bytes exceeds {MAX_REQUEST_BYTES}")
    try:
        request = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise Refused("request is not JSON") from None
    if not isinstance(request, dict) or request.get("v") != PROTOCOL_VERSION:
        raise Refused("request is not a version-1 object")
    op = request.get("op")
    if op == "status":
        if set(request) != {"v", "op"} or fds:
            raise Refused("status takes no fields and no fds")
        return {"op": "status"}
    if op == "spawn":
        if not set(request) <= {"v", "op", "env"}:
            raise Refused(f"unknown spawn fields {sorted(set(request) - {'v', 'op', 'env'})}")
        if len(fds) != 2 or not _is_pipe_end(fds[0], writable=False) or not _is_pipe_end(fds[1], writable=True):
            raise Refused("spawn needs exactly two fds: a pipe's read end, then a pipe's write end")
        return {"op": "spawn", "env": _validate_env(request.get("env", {}))}
    raise Refused(f"unknown op {str(op)[:40]!r}")


def worker_argv(python: str, script: str) -> list[str]:
    """The only program this launcher ever runs."""
    return [python, "-I", "-B", script, "--worker"]


# ---------------------------------------------------------------------------
# Wire helpers
# ---------------------------------------------------------------------------


def _close_all(fds) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def recv_request(conn: socket.socket, timeout: float = REQUEST_TIMEOUT_SECONDS) -> tuple[bytes, list[int]]:
    """Read one length-prefixed request and the fds attached to it. More than
    two fds, a truncated control message, an oversize length or a deadline
    miss closes every received fd and refuses."""
    deadline = time.monotonic() + timeout
    data = bytearray()
    fds: list[int] = []
    flags = getattr(socket, "MSG_CMSG_CLOEXEC", 0)
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise Refused("request deadline passed")
            conn.settimeout(remaining)
            need = 4 if len(data) < 4 else 4 + _LENGTH.unpack(bytes(data[:4]))[0]
            try:
                msg, ancdata, msg_flags, _addr = conn.recvmsg(need - len(data), socket.CMSG_SPACE(3 * 4), flags)
            except socket.timeout:
                raise Refused("request deadline passed") from None
            for level, kind, cdata in ancdata:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    got = array.array("i")
                    got.frombytes(cdata[: len(cdata) - (len(cdata) % got.itemsize)])
                    fds.extend(got)
            if msg_flags & getattr(socket, "MSG_CTRUNC", 0) or len(fds) > 2:
                raise Refused("too many fds attached")
            if not msg:
                raise Refused("connection closed mid-request")
            data.extend(msg)
            if len(data) >= 4:
                length = _LENGTH.unpack(bytes(data[:4]))[0]
                if length > MAX_REQUEST_BYTES:
                    raise Refused(f"request of {length} bytes exceeds {MAX_REQUEST_BYTES}")
                if len(data) == 4 + length:
                    return bytes(data[4:]), fds
    except BaseException:
        _close_all(fds)
        raise


def send_reply(conn: socket.socket, reply: dict) -> None:
    body = json.dumps(reply, separators=(",", ":")).encode("utf-8")
    conn.settimeout(REQUEST_TIMEOUT_SECONDS)
    conn.sendall(_LENGTH.pack(len(body)) + body)


def peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


# ---------------------------------------------------------------------------
# Spawning
# ---------------------------------------------------------------------------


def _libc():
    import ctypes

    return ctypes.CDLL(None, use_errno=True)


def _capabilities_zero() -> bool:
    try:
        with open("/proc/self/status") as handle:
            for line in handle:
                if line.startswith(("CapPrm:", "CapEff:", "CapAmb:")) and int(line.split()[1], 16):
                    return False
    except OSError:
        return False
    return True


def probe_network_namespace(libc=None) -> bool:
    """Can a child of this process enter a fresh network namespace?"""
    libc = libc or _libc()
    pid = os.fork()
    if pid == 0:
        os._exit(0 if libc.unshare(_CLONE_NEWNET) == 0 else 1)
    _pid, status = os.waitpid(pid, 0)
    return os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0


def probe_inet_sockets() -> bool:
    """Can this process (and so its workers) create an IPv4 or IPv6 UDP
    socket? False under systemd's RestrictAddressFamilies=AF_UNIX."""
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.socket(family, socket.SOCK_DGRAM).close()
        except OSError:
            continue
        return True
    return False


def probe_interfaces() -> list[str]:
    try:
        return sorted(name for _index, name in socket.if_nameindex())
    except OSError:
        return []


class Launcher:
    def __init__(self, *, server_uid: int, sandbox_uid: int, sandbox_gid: int,
                 python: str, script: str, netns: bool, peer=peer_uid):
        self.server_uid = server_uid
        self.sandbox_uid = sandbox_uid
        self.sandbox_gid = sandbox_gid
        self.argv = worker_argv(python, script)
        self.netns = netns
        self.inet = probe_inet_sockets()
        self.interfaces = probe_interfaces()
        self._peer = peer
        self._libc = _libc() if sys.platform.startswith("linux") else None
        self.workers: dict[socket.socket, subprocess.Popen] = {}

    def status(self) -> dict:
        return {"ok": True, "v": PROTOCOL_VERSION, "sandbox_uid": self.sandbox_uid,
                "sandbox_gid": self.sandbox_gid, "netns": self.netns,
                "inet_sockets": self.inet, "interfaces": self.interfaces}

    def _drop_privileges(self) -> None:
        """preexec_fn: runs in the forked child, before exec. Raising here
        aborts the spawn (Popen raises SubprocessError in the launcher)."""
        uid, gid = self.sandbox_uid, self.sandbox_gid
        if self.netns and self._libc.unshare(_CLONE_NEWNET) != 0:
            raise OSError("unshare(CLONE_NEWNET) failed")
        if self._libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError("PR_SET_NO_NEW_PRIVS failed")
        os.setgroups([])
        os.setresgid(gid, gid, gid)
        os.setresuid(uid, uid, uid)
        if os.getresuid() != (uid, uid, uid) or os.getresgid() != (gid, gid, gid) or os.getgroups():
            raise OSError("privileges did not drop")
        for regain in (lambda: os.setuid(0), lambda: os.setgid(0), lambda: os.seteuid(0)):
            try:
                regain()
            except PermissionError:
                continue
            raise OSError("dropped privileges could be regained")
        if not _capabilities_zero():
            raise OSError("capabilities survived the uid change")
        # After the uid change, which clears it: a worker dies with its launcher.
        if self._libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError("PR_SET_PDEATHSIG failed")

    def spawn(self, fds: list[int], env: dict[str, str]) -> subprocess.Popen:
        return subprocess.Popen(
            self.argv, stdin=fds[0], stdout=fds[1], stderr=subprocess.DEVNULL,
            env=env, cwd="/", close_fds=True, start_new_session=True,
            preexec_fn=self._drop_privileges,
        )

    def accept(self, conn: socket.socket) -> subprocess.Popen | None:
        """Serve one connection's request. Returns the worker to watch, or
        None when the connection is finished (status, refusal)."""
        try:
            check_peer(self._peer(conn), self.server_uid)
        except (Refused, OSError) as exc:
            log(f"refused: {exc}")
            conn.close()
            return None
        fds: list[int] = []
        try:
            body, fds = recv_request(conn)
            request = parse_request(body, fds)
            if request["op"] == "status":
                send_reply(conn, self.status())
                conn.close()
                return None
            if len(self.workers) >= MAX_WORKERS:
                raise Refused(f"{MAX_WORKERS} workers already running")
            proc = self.spawn(fds, request["env"])
        except (Refused, OSError, subprocess.SubprocessError, ValueError) as exc:
            log(f"refused: {type(exc).__name__}: {exc}")
            try:
                send_reply(conn, {"ok": False, "error": str(exc)[:500]})
            except OSError:
                pass
            conn.close()
            return None
        finally:
            _close_all(fds)
        try:
            send_reply(conn, {"ok": True, "pid": proc.pid, "netns": self.netns})
        except OSError:
            self.finish(conn, proc)
            return None
        self.workers[conn] = proc
        return proc

    def finish(self, conn: socket.socket, proc: subprocess.Popen) -> None:
        """The server is done with this worker (or gone): kill and reap."""
        self.workers.pop(conn, None)
        if proc.poll() is None:  # not reaped, so the pid is still ours
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        conn.close()

    def serve(self, listener: socket.socket) -> None:
        selector = selectors.DefaultSelector()
        selector.register(listener, selectors.EVENT_READ, None)
        while True:
            for key, _events in selector.select(timeout=30):
                if key.data is None:
                    try:
                        conn, _addr = listener.accept()
                    except OSError:
                        continue
                    conn.setblocking(True)
                    proc = self.accept(conn)
                    if proc is not None:
                        selector.register(conn, selectors.EVENT_READ, proc)
                else:
                    selector.unregister(key.fileobj)
                    self.finish(key.fileobj, key.data)
            for proc in list(self.workers.values()):
                proc.poll()  # reap workers that exited by themselves

    def shutdown(self) -> None:
        for conn, proc in list(self.workers.items()):
            self.finish(conn, proc)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


def _listen(path: str, server_gid: int) -> socket.socket:
    directory = os.path.dirname(path)
    os.makedirs(directory, mode=0o750, exist_ok=True)
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
        raise SystemExit(f"{directory} must be a directory owned by root")
    os.chown(directory, 0, server_gid)
    os.chmod(directory, 0o750)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o117)
    try:
        listener.bind(path)
    finally:
        os.umask(old)
    os.chown(path, 0, server_gid)
    os.chmod(path, 0o660)
    listener.listen(64)
    listener.setblocking(False)
    return listener


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Start object sandbox workers as an unprivileged user.")
    parser.add_argument("--socket", default=DEFAULT_SOCKET)
    parser.add_argument("--server-user", required=True, help="the only user allowed to connect")
    parser.add_argument("--sandbox-user", required=True, help="the user workers run as")
    parser.add_argument("--python", required=True, help="interpreter for the worker")
    parser.add_argument("--worker", required=True, help="path to object_sandbox.py")
    parser.add_argument("--no-netns", action="store_true", help="never put workers in a network namespace")
    args = parser.parse_args(argv)

    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        log("must run as root on Linux")
        return 2
    server = pwd.getpwnam(args.server_user)
    sandbox = pwd.getpwnam(args.sandbox_user)
    if 0 in (sandbox.pw_uid, sandbox.pw_gid) or sandbox.pw_uid == server.pw_uid or sandbox.pw_gid == server.pw_gid:
        log(f"refusing: {args.sandbox_user} must have its own non-root uid and gid, distinct from {args.server_user}")
        return 2
    for path in (args.python, args.worker):
        if not os.path.isabs(path) or not os.path.isfile(path):
            log(f"refusing: {path} is not an absolute path to a file")
            return 2

    netns = False if args.no_netns else probe_network_namespace()
    launcher = Launcher(server_uid=server.pw_uid, sandbox_uid=sandbox.pw_uid, sandbox_gid=sandbox.pw_gid,
                        python=args.python, script=args.worker, netns=netns)
    listener = _listen(args.socket, server.pw_gid)

    def stop(_signum, _frame):
        launcher.shutdown()
        try:
            os.unlink(args.socket)
        except OSError:
            pass
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"listening on {args.socket}: workers run as {args.sandbox_user} (uid {sandbox.pw_uid}); "
        f"network namespace per worker: {'yes' if netns else 'no (needs CAP_SYS_ADMIN)'}; "
        f"IP sockets: {'possible' if launcher.inet else 'blocked'}; only uid {server.pw_uid} may connect")
    launcher.serve(listener)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
