"""User-namespace objects (``u_<uid>_*``) run here, behind an OS wall.

Why this exists
---------------
The askrobots object server screened user code with an AST allow-list that
still let ``os``, ``pathlib``, ``urllib`` and ``open()`` through; an offline
probe object read environment secrets, the server's code and another user's
object, wrote files and made HTTP calls. In this server, before this module,
an object could read ``DBBASIC_ADMIN_TOKEN`` from ``os.environ``, list and
write the data directory, run programs and open sockets -- acceptable only
because just admins could write source. A scanner is not a wall; the OS is.
So user code never runs in the server process, the admin warm pool or the
spawn path. It runs here:

1. **A fresh, single-use worker process** (``python -I -B object_sandbox.py
   --worker``) started with a scrubbed environment (PATH, LANG, LC_*, TZ and
   nothing else: no ``DBBASIC_*``, no tokens).
2. **Before any user code is read**, the worker sets rlimits (CPU seconds,
   address space, ``RLIMIT_FSIZE=0``, a small ``RLIMIT_NOFILE``,
   ``RLIMIT_CORE=0``, ``RLIMIT_NPROC=0``) and then a Landlock domain that
   handles every filesystem, network and scope right the running kernel
   accepts, granting only read access to the Python installation's
   ``sys.path`` directories (never the repo, data or objects directories).
   Execute is denied everywhere; TCP bind/connect are denied for every port;
   abstract UNIX sockets and signals cannot leave the domain.
3. The parent reads the object's source and sends it over the pipe, so the
   sandbox never needs the objects directory. ``_state_manager``,
   ``_logger``, ``_files`` and ``_runtime`` in the worker are proxies: every
   call is a message the parent validates, size-limits and performs with the
   ordinary helpers bound to THAT object id. A worker that sends anything the
   parent does not expect is killed, not argued with.
4. The worker serves exactly one request and is then killed (its whole
   process group). Spares are pre-started and already sandboxed, so the boot
   cost is off the request path; a worker that ever held user code is never
   reused, for anyone.

Why these choices
-----------------
- ``RLIMIT_NPROC = 0``: the brief worried it is unreliable because it counts
  the uid's processes. It counts them, which is exactly why 0 works: the
  kernel refuses fork/clone while ``processes(uid) >= limit``, and a running
  worker always has at least one. The exception is a privileged process
  (root or ``CAP_SYS_RESOURCE``), so the worker refuses to boot as root.
  Landlock's execute denial covers ``exec`` independently; the two together
  stop ``fork``, ``subprocess`` and ``os.system``. Threads count too, so
  user code cannot start threads.
- **A different uid, from a root launcher** (object_sandbox_launcher.py).
  Landlock has no right for metadata changes, so a worker running as the
  server's uid could ``chmod``/``utime`` every file the server owns and
  ``stat`` its way around other customers' objects. A worker started by the
  launcher runs as a dedicated sandbox user that owns nothing, the data and
  objects directories are mode 0700 (``protect_private_dirs``), and the
  server cannot be signalled by a uid that is not its own.
- **Landlock ABI >= 4 with the launcher.** ABI 4 adds TCP control. Until
  ABI 6 a Landlocked process may still ``kill()`` any process of its own uid;
  with uid separation that uid is the sandbox user, not the server. A worker
  that finds itself running as the server's uid on an ABI < 6 kernel refuses
  to boot.
- **Every right the kernel accepts is handled**, found by asking the kernel
  bit by bit rather than from a table, so a newer kernel's new right (for
  example control over UNIX-socket resolution) is denied without a code
  change. Only READ_FILE/READ_DIR are ever granted.
- **One process per request** rather than one per user: per-user reuse would
  keep module globals alive between callers of the same object, and the
  saving is small once spares are pre-started (see docs/runtime-contract.md
  "User Object Isolation" for the measured numbers).
- **stdlib modules with C dependencies are imported before the wall** (see
  ``_PRELOAD_MODULES``): after Landlock the shared libraries they link (for
  example libcrypto) are unreadable, so ``import hashlib`` would fail later.

What the wall does NOT cover (documented, not hidden): UDP and other socket
families Landlock does not mediate on the running kernel when the worker has
no network namespace of its own, signals between concurrently running
workers on kernels without Landlock signal scoping (ABI < 6: they share the
sandbox uid), CPU and cache side channels, kernel bugs, and anything a
*system* object does when user code calls it (that object runs on the
normal path with the caller's identity).

Fail closed: without a reachable launcher, without Landlock ABI >= 4
(macOS, older kernels, a container whose seccomp profile hides the
syscalls), or when the server runs as root, user objects are refused with
``UserCodeIsolationUnavailableError`` (HTTP 503) unless
``DBBASIC_USER_CODE_ISOLATION=unsafe-dev`` is set -- development only: the
same worker and proxies, without the kernel wall (and through the launcher
when one is running).

This file is also the worker program. Its top level imports only the
standard library, so the worker never loads server code; parent-side code
imports server modules lazily.
"""
from __future__ import annotations

import base64
import json
import os
import re
import struct
import sys
import time
from datetime import datetime, timezone

# ``typing`` and ``traceback`` are not imported at the top: this file is also
# the worker program, and on Python 3.14 ``traceback`` alone (it pulls in
# ``_colorize``) cost ~9 ms of every worker boot, measured with -X importtime.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any

# ---------------------------------------------------------------------------
# Configuration (parent side reads env; the worker gets values over the pipe)
# ---------------------------------------------------------------------------

ISOLATION_ENV = "DBBASIC_USER_CODE_ISOLATION"
UNSAFE_DEV = "unsafe-dev"
POOL_SIZE_ENV = "DBBASIC_USER_CODE_POOL_SIZE"
TIMEOUT_ENV = "DBBASIC_USER_CODE_TIMEOUT_SECONDS"
CPU_SECONDS_ENV = "DBBASIC_USER_CODE_CPU_SECONDS"
MEMORY_MB_ENV = "DBBASIC_USER_CODE_MEMORY_MB"
MAX_FILES_ENV = "DBBASIC_USER_CODE_MAX_OPEN_FILES"
MAX_MESSAGE_BYTES_ENV = "DBBASIC_USER_CODE_MAX_MESSAGE_BYTES"
MAX_HELPER_CALLS_ENV = "DBBASIC_USER_CODE_MAX_HELPER_CALLS"

DEFAULT_POOL_SIZE = 2
DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_CPU_SECONDS = 10
DEFAULT_MEMORY_MB = 512
DEFAULT_MAX_OPEN_FILES = 32
DEFAULT_MAX_MESSAGE_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_HELPER_CALLS = 10_000
BOOT_TIMEOUT_SECONDS = 10.0

# With the launcher (uid separation): TCP control is the floor. A worker
# that runs as the server's own uid additionally needs signal scoping (6).
MIN_LANDLOCK_ABI = 4
SAME_UID_MIN_LANDLOCK_ABI = 6

LAUNCHER_SOCKET_ENV = "DBBASIC_SANDBOX_LAUNCHER_SOCKET"
DEFAULT_LAUNCHER_SOCKET = "/run/dbbasic-sandbox/launcher.sock"
_LAUNCHER_PROTOCOL = 1
_LAUNCHER_CACHE_SECONDS = 5.0

ISOLATION_ERROR_TYPE = "UserCodeIsolationUnavailableError"
PROTOCOL_ERROR_TYPE = "ObjectSandboxProtocolError"
_TIMEOUT_ERROR_TYPE = "ObjectExecutionTimeoutError"  # == object_execution.TIMEOUT_ERROR_TYPE
_WORKER_ERROR_TYPE = "ObjectWorkerError"  # == object_execution.WORKER_ERROR_TYPE

# Environment keys a worker may inherit. Everything else -- DBBASIC_*,
# tokens, cloud credentials -- never reaches the process.
_ENV_ALLOW = ("PATH", "LANG", "TZ", "PYTHONHASHSEED", "PYTHONDONTWRITEBYTECODE")
_ENV_ALLOW_PREFIX = ("LC_",)

# Imported in the worker before the wall goes up. Only modules whose C
# extension links a system library outside the Python tree need this (after
# the wall, libbz2/liblzma/libcrypto/libuuid are unreadable), plus the few
# nearly every object uses. Everything else in the stdlib imports normally
# later. Measured: the full "common stdlib" list cost ~40ms per worker boot;
# this one costs a fraction of that.
_PRELOAD_MODULES = (
    "json", "datetime", "re", "math", "random", "decimal",
    "hashlib", "hmac", "zlib", "bz2", "lzma", "uuid",
)

_LENGTH = struct.Struct(">I")
_BYTES_TAG = "__dbbasic_bytes__"

# A scheduled method (object_schedule, ``_schedule``) is named by its
# function name, not an HTTP verb. Public names only: a scheduled run can
# never reach a ``_helper`` or an injected ``_state_manager``. Defined here
# because the sandbox worker imports nothing but the standard library.
SCHEDULED_METHOD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,59}")


def call_scheduled(func, payload):
    """Call a scheduled method the way the askrobots runtime did -- with no
    arguments -- unless its signature needs one, then with the payload."""
    import inspect

    try:
        inspect.signature(func).bind()
    except TypeError:
        return func(payload)
    except ValueError:  # no introspectable signature
        return func()
    return func()


# ---------------------------------------------------------------------------
# Wire format (both sides): 4-byte big-endian length + UTF-8 JSON. Bytes
# values travel as {"__dbbasic_bytes__": "<base64>"}.
# ---------------------------------------------------------------------------


def _to_wire(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        return {_BYTES_TAG: base64.b64encode(bytes(value)).decode("ascii")}
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if not isinstance(key, str):
                if isinstance(key, (int, float, bool)) or key is None:
                    key = json.dumps(key)
                else:
                    raise TypeError(f"keys must be str, not {type(key).__name__}")
            out[key] = _to_wire(item)
        return out
    if isinstance(value, (list, tuple)):
        return [_to_wire(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _from_wire(value: Any) -> Any:
    if isinstance(value, dict):
        if len(value) == 1 and _BYTES_TAG in value:
            raw = value[_BYTES_TAG]
            if not isinstance(raw, str):
                raise ValueError("bad bytes value")
            return base64.b64decode(raw.encode("ascii"), validate=True)
        return {key: _from_wire(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_from_wire(item) for item in value]
    return value


def _encode(message: dict[str, Any]) -> bytes:
    body = json.dumps(_to_wire(message), separators=(",", ":")).encode("utf-8")
    return _LENGTH.pack(len(body)) + body


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# Landlock (Linux), through ctypes. Syscall numbers 444/445/446 are the same
# on every architecture that has them (x86_64, aarch64, ...).
# ---------------------------------------------------------------------------

_SYS_CREATE_RULESET = 444
_SYS_ADD_RULE = 445
_SYS_RESTRICT_SELF = 446
_CREATE_RULESET_VERSION = 1
_RULE_PATH_BENEATH = 1
_PR_SET_NO_NEW_PRIVS = 38

FS_EXECUTE = 1 << 0
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
NET_BIND_TCP = 1 << 0
NET_CONNECT_TCP = 1 << 1
SCOPE_ABSTRACT_UNIX_SOCKET = 1 << 0
SCOPE_SIGNAL = 1 << 1

_libc = None


def _syscall():
    global _libc
    if _libc is None:
        import ctypes

        _libc = ctypes.CDLL(None, use_errno=True)
        _libc.syscall.restype = ctypes.c_long
    return _libc


def landlock_abi() -> int:
    """The running kernel's Landlock ABI version, 0 when there is none.

    Tests monkeypatch this to simulate a kernel without Landlock."""
    if not sys.platform.startswith("linux"):
        return 0
    try:
        import ctypes

        libc = _syscall()
        abi = libc.syscall(_SYS_CREATE_RULESET, None, ctypes.c_size_t(0), ctypes.c_uint32(_CREATE_RULESET_VERSION))
    except Exception:
        return 0
    return int(abi) if abi > 0 else 0


def _ruleset_attr(abi: int):
    import ctypes

    class RulesetAttr(ctypes.Structure):
        _fields_ = [
            ("handled_access_fs", ctypes.c_uint64),
            ("handled_access_net", ctypes.c_uint64),
            ("scoped", ctypes.c_uint64),
        ]

    size = 8 if abi < 4 else 16 if abi < 6 else 24
    return RulesetAttr, size


def _try_ruleset(attr_cls, size: int, fs: int, net: int, scoped: int) -> int:
    import ctypes

    attr = attr_cls(fs, net, scoped)
    fd = _syscall().syscall(_SYS_CREATE_RULESET, ctypes.byref(attr), ctypes.c_size_t(size), ctypes.c_uint32(0))
    return int(fd)


def _supported_rights(abi: int) -> tuple[int, int, int]:
    """Every fs/net/scope right this kernel accepts, asked one bit at a time.

    Discovered rather than tabulated so a kernel newer than this code still
    has its new rights handled (= denied, since we grant only reads)."""
    attr_cls, size = _ruleset_attr(abi)
    found = [0, 0, 0]
    fields = [0] if abi < 4 else [0, 1] if abi < 6 else [0, 1, 2]
    for field in fields:
        for bit in range(64):
            values = [0, 0, 0]
            values[field] = 1 << bit
            fd = _try_ruleset(attr_cls, size, *values)
            if fd >= 0:
                os.close(fd)
                found[field] |= 1 << bit
    return found[0], found[1], found[2]


def _apply_landlock(read_paths: list[str], abi: int) -> dict[str, int]:
    import ctypes

    libc = _syscall()
    fs, net, scoped = _supported_rights(abi)
    if not fs & FS_EXECUTE or not net & NET_CONNECT_TCP or not net & NET_BIND_TCP:
        raise OSError("Landlock does not report execute and TCP control")
    if abi >= 6 and (not scoped & SCOPE_SIGNAL or not scoped & SCOPE_ABSTRACT_UNIX_SOCKET):
        raise OSError("Landlock does not report signal and abstract-socket scoping")
    attr_cls, size = _ruleset_attr(abi)
    ruleset_fd = _try_ruleset(attr_cls, size, fs, net, scoped)
    if ruleset_fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset failed")

    class PathBeneath(ctypes.Structure):
        _pack_ = 1
        _fields_ = [("allowed_access", ctypes.c_uint64), ("parent_fd", ctypes.c_int32)]

    try:
        for path in read_paths:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except OSError:
                continue
            try:
                allowed = FS_READ_FILE | (FS_READ_DIR if os.path.isdir(path) else 0)
                rule = PathBeneath(allowed & fs, fd)
                if libc.syscall(_SYS_ADD_RULE, ruleset_fd, _RULE_PATH_BENEATH, ctypes.byref(rule), ctypes.c_uint32(0)) != 0:
                    raise OSError(ctypes.get_errno(), f"landlock_add_rule failed for {path}")
            finally:
                os.close(fd)
        if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) failed")
        if libc.syscall(_SYS_RESTRICT_SELF, ruleset_fd, ctypes.c_uint32(0)) != 0:
            raise OSError(ctypes.get_errno(), "landlock_restrict_self failed")
    finally:
        os.close(ruleset_fd)
    return {"abi": abi, "fs": fs, "net": net, "scoped": scoped}


def _overlaps(path: str, others: list[str]) -> bool:
    for other in others:
        if path == other or path.startswith(other.rstrip("/") + "/") or other.startswith(path.rstrip("/") + "/"):
            return True
    return False


def _python_read_paths(deny: list[str]) -> list[str]:
    """The interpreter's own sys.path directories (stdlib, lib-dynload,
    site-packages), minus anything overlapping the server's repo, data or
    objects directories. An editable install puts the repo itself on
    sys.path; the overlap rule drops it."""
    paths = []
    candidates = [p for p in sys.path if p and os.path.isabs(p)]
    candidates.append("/usr/share/zoneinfo")  # zoneinfo without tzdata
    for candidate in candidates:
        real = os.path.realpath(candidate)
        if not os.path.exists(real) or _overlaps(real, deny) or real in paths:
            continue
        paths.append(real)
    return paths


# ---------------------------------------------------------------------------
# Worker side
# ---------------------------------------------------------------------------


class _WorkerChannel:
    def __init__(self, read_fd: int, write_fd: int):
        self.read_fd = read_fd
        self.write_fd = write_fd

    def send(self, message: dict[str, Any]) -> None:
        data = _encode(message)
        view = memoryview(data)
        while view:
            written = os.write(self.write_fd, view)
            view = view[written:]

    def _read_exact(self, size: int) -> bytes:
        chunks = []
        while size:
            chunk = os.read(self.read_fd, min(size, 1 << 20))
            if not chunk:
                raise EOFError("parent closed the pipe")
            chunks.append(chunk)
            size -= len(chunk)
        return b"".join(chunks)

    def recv(self) -> dict[str, Any]:
        (length,) = _LENGTH.unpack(self._read_exact(4))
        return _from_wire(json.loads(self._read_exact(length).decode("utf-8")))


# Mirrors of the server-side exception classes, so ``except
# PermissionError`` and the error-type names in results match in-process
# execution exactly.
class ObjectLoadError(Exception):
    pass


class MethodNotSupportedError(Exception):
    pass


class ObjectMethodExecutionError(Exception):
    pass


class CompositionError(RuntimeError):
    pass


class CompositionDeniedError(CompositionError, PermissionError):
    pass


class CompositionNotFoundError(CompositionError, LookupError):
    pass


class CompositionDepthError(CompositionError):
    pass


class ScheduleError(ValueError):
    """A _schedule/_unschedule call the scheduler refuses (a ValueError, so
    ``except ValueError`` in ported objects still catches it)."""


# Names an object answers HTTP with. Scheduling one would make the daemon
# call the request handler with no request: refused, whatever the case.
HTTP_VERB_NAMES = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"})


_MIRRORED = {
    cls.__name__: cls
    for cls in (ScheduleError, CompositionError, CompositionDeniedError, CompositionNotFoundError, CompositionDepthError)
}
_BUILTIN_ERRORS = {
    "ValueError", "TypeError", "KeyError", "LookupError", "IndexError",
    "FileNotFoundError", "FileExistsError", "IsADirectoryError", "PermissionError",
    "RuntimeError", "OSError", "NotImplementedError", "AttributeError",
}


def _remote_exception(error: Any) -> BaseException:
    if not isinstance(error, dict):
        return RuntimeError("helper call failed")
    name = str(error.get("type") or "RuntimeError")
    message = str(error.get("message") or "")
    if name in _MIRRORED:
        return _MIRRORED[name](message)
    if name in _BUILTIN_ERRORS:
        return getattr(__import__("builtins"), name)(message)
    # A server-side class (InvalidObjectFilenameError, ...) keeps its name and
    # its nearest builtin base, so ``except ValueError`` still catches it.
    base = getattr(__import__("builtins"), str(error.get("base") or ""), None)
    if not (isinstance(base, type) and issubclass(base, Exception)):
        base = RuntimeError
    return type(name, (base,), {})(message)


class _Remote:
    """Base for helper proxies: one call = one round trip to the parent."""

    def __init__(self, channel: _WorkerChannel, helper: str, handle: int):
        object.__setattr__(self, "_channel", channel)
        object.__setattr__(self, "_helper", helper)
        object.__setattr__(self, "_handle", handle)

    def _call(self, op: str, *args: Any, **kwargs: Any) -> Any:
        channel = object.__getattribute__(self, "_channel")
        channel.send({
            "t": "call",
            "helper": object.__getattribute__(self, "_helper"),
            "h": object.__getattribute__(self, "_handle"),
            "op": op,
            "args": list(args),
            "kwargs": kwargs,
        })
        reply = channel.recv()
        if reply.get("t") != "reply":
            raise RuntimeError("unexpected reply from the object server")
        if reply.get("ok"):
            return reply.get("value")
        raise _remote_exception(reply.get("error"))


class StateManagerProxy(_Remote):
    def get(self, key, default=None):
        return self._call("get", key, default)

    def set(self, key, value):
        return self._call("set", key, value)

    def increment(self, key, delta=1):
        return self._call("increment", key, delta)

    def delete(self, key):
        return self._call("delete", key)

    def delete_many(self, keys):
        return self._call("delete_many", list(keys))

    def update(self, set_items, *, after_set=None):
        if after_set is not None:
            raise TypeError("update(after_set=...) is not available to user objects")
        return self._call("update", dict(set_items))

    def get_all(self):
        return self._call("get_all")

    def reload(self):
        return self._call("reload")


class LoggerProxy(_Remote):
    def log(self, level, message, **fields):
        return self._call("log", level, message, **fields)

    def debug(self, message, **fields):
        return self._call("debug", message, **fields)

    def info(self, message, **fields):
        return self._call("info", message, **fields)

    def warning(self, message, **fields):
        return self._call("warning", message, **fields)

    def error(self, message, **fields):
        return self._call("error", message, **fields)

    def critical(self, message, **fields):
        return self._call("critical", message, **fields)

    def get_logs(self, *, level=None, limit=None, offset=0, **filters):
        return self._call("get_logs", level=level, limit=limit, offset=offset, **filters)


class FileStoreProxy(_Remote):
    def put(self, filename, content):
        if not isinstance(content, (bytes, bytearray)):
            raise TypeError("_files.put content must be bytes")
        return self._call("put", filename, bytes(content))

    def get(self, filename):
        return self._call("get", filename)

    def delete(self, filename):
        return self._call("delete", filename)

    def list(self):
        return self._call("list")

    def exists(self, filename):
        return self._call("exists", filename)

    @property
    def files_dir(self):
        raise PermissionError("_files.files_dir is not available to user objects; use put/get/list")


class LoadedObjectProxy(_Remote):
    """What ``_runtime.load_object`` returns inside the sandbox."""

    def __init__(self, channel, handle: int, object_id: str):
        super().__init__(channel, "object", handle)
        object.__setattr__(self, "object_id", object_id)
        object.__setattr__(self, "state_manager", StateManagerProxy(channel, "state", handle))
        object.__setattr__(self, "logger", LoggerProxy(channel, "log", handle))
        object.__setattr__(self, "file_manager", FileStoreProxy(channel, "files", handle))

    def execute(self, method, payload):
        return self._call("execute", method, payload)


class ComposerProxy(_Remote):
    def load_object(self, object_id, *_ignored, **_ignored_kw):
        info = self._call("load_object", object_id)
        return LoadedObjectProxy(object.__getattribute__(self, "_channel"), int(info["h"]), info["object_id"])


class ScheduleProxy(_Remote):
    def schedule(self, interval_seconds, method_name):
        return self._call("schedule", interval_seconds, method_name)

    def unschedule(self, method_name=None):
        return self._call("unschedule", method_name)


def _schedule_helpers(channel, module):
    """``_schedule``/``_unschedule`` for the object in this worker. They take
    no object id: the parent binds every call to the object it is running."""
    proxy = ScheduleProxy(channel, "schedule", 0)

    def _schedule(interval_seconds, method_name):
        if isinstance(method_name, str) and not callable(getattr(module, method_name, None)):
            raise ScheduleError(f"this object has no function {method_name!r} to schedule")
        return proxy.schedule(interval_seconds, method_name)

    def _unschedule(method_name=None):
        return proxy.unschedule(method_name)

    return _schedule, _unschedule


def _set_rlimits(limits: dict[str, int], strict: bool) -> None:
    import resource
    import signal

    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # EFBIG instead of death
    wanted = [
        ("RLIMIT_CORE", 0, 0),
        ("RLIMIT_FSIZE", 0, 0),
        ("RLIMIT_NOFILE", limits["nofile"], limits["nofile"]),
        ("RLIMIT_CPU", limits["cpu"], limits["cpu"] + 1),
        ("RLIMIT_NPROC", 0, 0),
    ]
    if sys.platform.startswith("linux"):
        wanted.append(("RLIMIT_AS", limits["as"], limits["as"]))
    for name, soft, hard in wanted:
        try:
            resource.setrlimit(getattr(resource, name), (soft, hard))
        except (ValueError, OSError, AttributeError):
            if strict:
                raise


def _worker_boot(channel: _WorkerChannel, config: dict[str, Any]) -> dict[str, Any]:
    landlock = config.get("mode") != UNSAFE_DEV
    for name in _PRELOAD_MODULES:
        try:
            __import__(name)
        except Exception:
            pass
    if landlock:
        if os.geteuid() == 0:
            raise OSError("refusing to sandbox user code as root: RLIMIT_NPROC does not bind root")
        abi = landlock_abi()
        if abi < int(config.get("min_abi", MIN_LANDLOCK_ABI)):
            raise OSError(f"Landlock ABI {abi} is below the required {config.get('min_abi')}")
        # Belt and braces for the launcher: a worker that is (somehow) the
        # server's own uid could signal it without Landlock signal scoping.
        if os.getuid() == config.get("server_uid") and config.get("separated"):
            raise OSError("the launcher was meant to start this worker as another user")
        if os.getuid() == config.get("server_uid") and abi < SAME_UID_MIN_LANDLOCK_ABI:
            raise OSError(f"running as the server's uid needs Landlock ABI >= {SAME_UID_MIN_LANDLOCK_ABI}, "
                          f"this kernel has {abi}")
        _syscall()  # load libc before NOFILE/AS tighten and before the wall
        read_paths = _python_read_paths([str(p) for p in config.get("deny", [])])
        _set_rlimits(config["limits"], strict=True)
        info = _apply_landlock(read_paths, abi)
        info["read_paths"] = read_paths
        return info
    _set_rlimits(config["limits"], strict=False)
    return {"abi": 0}


def _scrub(text: str, path: str) -> str:
    """Hide the absolute path of the user's own file in free text."""
    import os

    if path and path != os.path.basename(path):
        text = text.replace(path, os.path.basename(path))
    return text


def user_traceback(exc: BaseException, path: str, source: str | None = None) -> str:
    """The part of a failure a customer may see: only frames from their own
    source file, named by file name (not the server's data directory) with
    their own line numbers. Server frames and paths (/opt/..., /data/...)
    are left out; the exception line itself is added by the caller."""
    import os
    import traceback

    name = os.path.basename(path)
    source_lines = source.splitlines() if isinstance(source, str) else []
    lines: list[str] = []
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.filename != path:
            continue
        lines.append(f'  File "{name}", line {frame.lineno}, in {frame.name}')
        # The worker cannot read the file back (the wall); the source it was
        # handed is the same text.
        text = frame.line
        if not text and frame.lineno and 0 < frame.lineno <= len(source_lines):
            text = source_lines[frame.lineno - 1]
        if text:
            lines.append(f"    {text.strip()}")
    if isinstance(exc, SyntaxError) and exc.lineno:
        lines.append(f'  File "{name}", line {exc.lineno}')
    if not lines:
        return ""
    return "Traceback (most recent call last):\n" + "\n".join(lines) + "\n"


def _worker_execute(channel: _WorkerChannel, request: dict[str, Any]) -> dict[str, Any]:
    import types

    object_id = str(request.get("object_id") or "")
    named = request.get("named") is True
    method_name = str(request.get("method") or "GET")
    if not named:
        method_name = method_name.upper()
    path = str(request.get("path") or object_id)
    payload = request.get("payload") or {}
    source = request.get("source")
    try:
        module = types.ModuleType("_dbbasic_object_" + "".join(c if c.isalnum() or c == "_" else "_" for c in object_id))
        module.__file__ = path
        module.__package__ = ""
        try:
            exec(compile(source, path, "exec"), module.__dict__)
        except Exception as exc:
            raise ObjectLoadError(
                f"Failed to load object {object_id}: "
                f"{type(exc).__name__}: {_scrub(str(exc), path)}\n{user_traceback(exc, path, source)}"
            ) from exc
        # Helpers are injected after the module body runs, as PythonObject does.
        module._state_manager = StateManagerProxy(channel, "state", 0)
        module._logger = LoggerProxy(channel, "log", 0)
        module._files = FileStoreProxy(channel, "files", 0)
        module._runtime = ComposerProxy(channel, "runtime", 0)
        module._schedule, module._unschedule = _schedule_helpers(channel, module)
        if named and not SCHEDULED_METHOD_RE.fullmatch(method_name):
            raise MethodNotSupportedError(f"{method_name!r} is not a schedulable method name")
        func = getattr(module, method_name, None)
        if not callable(func):
            available = [n for n in ("GET", "POST", "PUT", "DELETE") if callable(getattr(module, n, None))]
            raise MethodNotSupportedError(
                f"Method {method_name} not supported by object {object_id}. Available methods: {available}"
            )
        try:
            output = call_scheduled(func, payload) if named else func(payload)
        except CompositionDepthError:
            raise
        except Exception as exc:
            raise ObjectMethodExecutionError(
                f"{method_name} failed for object {object_id}: "
                f"{type(exc).__name__}: {_scrub(str(exc), path)}\n{user_traceback(exc, path, source)}"
            ) from exc
    except BaseException as exc:
        return {
            "t": "result",
            "ok": False,
            "error": {
                "type": type(exc).__name__,
                "message": str(exc),
                "traceback": "",  # the message carries the customer-safe frames
            },
        }
    try:
        _encode({"result": output})
    except (TypeError, ValueError) as exc:
        return {
            "t": "result",
            "ok": False,
            "error": {"type": _WORKER_ERROR_TYPE, "message": f"Object result can't be returned: {exc}", "traceback": ""},
        }
    return {"t": "result", "ok": True, "result": output}


def _worker_main() -> int:
    # The protocol gets private fds; 0/1/2 point at /dev/null so print() and
    # input() in user code cannot corrupt the stream or spam server logs.
    proto_in = os.dup(0)
    proto_out = os.dup(1)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    os.close(devnull)
    channel = _WorkerChannel(proto_in, proto_out)
    try:
        config = channel.recv()
        if config.get("t") != "boot":
            return 2
        info = _worker_boot(channel, config)
    except BaseException as exc:
        try:
            channel.send({"t": "boot_error", "message": f"{type(exc).__name__}: {exc}"})
        except BaseException:
            pass
        return 3
    channel.send({"t": "ready", **{k: v for k, v in info.items() if k != "read_paths"}})
    try:
        request = channel.recv()
    except BaseException:
        return 0
    if request.get("t") != "run":
        return 2
    try:
        response = _worker_execute(channel, request)
    except BaseException as exc:  # a broken proxy round trip, EOF, ...
        response = {"t": "result", "ok": False, "error": {"type": type(exc).__name__, "message": str(exc), "traceback": ""}}
    try:
        channel.send(response)
    except BaseException:
        return 4
    return 0


# ---------------------------------------------------------------------------
# Parent side
# ---------------------------------------------------------------------------


class SandboxProtocolError(Exception):
    """The worker sent something the parent does not accept."""


class _SandboxTimeout(Exception):
    pass


class _WorkerGone(Exception):
    pass


def _env_number(name: str, default: float, *, minimum: float = 0) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        return default
    return value if value >= minimum else default


def isolation_mode() -> str:
    """``landlock`` (default, fail closed) or ``unsafe-dev``."""
    return UNSAFE_DEV if os.environ.get(ISOLATION_ENV, "").strip().lower() == UNSAFE_DEV else "landlock"


def launcher_socket() -> str:
    return os.environ.get(LAUNCHER_SOCKET_ENV, "").strip() or DEFAULT_LAUNCHER_SOCKET


def _recv_exact(conn, size: int) -> bytes:
    chunks = []
    while size:
        chunk = conn.recv(size)
        if not chunk:
            raise OSError("sandbox launcher closed the connection")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _launcher_call(message: dict[str, Any], fds: tuple[int, ...] = (), timeout: float = BOOT_TIMEOUT_SECONDS):
    """One request to the launcher: (open connection, reply dict). Raises
    OSError for anything that is not a well-formed reply."""
    import array
    import socket

    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(timeout)
        conn.connect(launcher_socket())
        body = json.dumps(message, separators=(",", ":")).encode("utf-8")
        data = _LENGTH.pack(len(body)) + body
        if fds:
            conn.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))])
        else:
            conn.sendall(data)
        (length,) = _LENGTH.unpack(_recv_exact(conn, 4))
        if length > 65536:
            raise OSError("oversize reply from the sandbox launcher")
        try:
            reply = json.loads(_recv_exact(conn, length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise OSError("malformed reply from the sandbox launcher") from exc
        if not isinstance(reply, dict):
            raise OSError("malformed reply from the sandbox launcher")
    except BaseException:
        conn.close()
        raise
    return conn, reply


_LAUNCHER_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def launcher_info() -> dict[str, Any] | None:
    """The launcher's status, or None when no launcher answers -- or when
    the one that answers would run workers as this process's own uid (that
    is no separation at all). Positive answers are cached for 5 seconds;
    tests monkeypatch this to simulate either."""
    if not hasattr(os, "getuid"):
        return None
    path = launcher_socket()
    cached = _LAUNCHER_CACHE.get(path)
    if cached is not None and time.monotonic() - cached[0] < _LAUNCHER_CACHE_SECONDS:
        return cached[1]
    try:
        conn, reply = _launcher_call({"v": _LAUNCHER_PROTOCOL, "op": "status"}, timeout=2.0)
        conn.close()
    except OSError:
        return None
    uid = reply.get("sandbox_uid")
    if reply.get("ok") is not True or not isinstance(uid, int) or uid in (0, os.getuid()):
        return None
    _LAUNCHER_CACHE[path] = (time.monotonic(), reply)
    return reply


def _private_paths() -> list[str]:
    """What the sandbox user must not traverse, stat or touch: the data
    directory, every object root, a separate backups directory and the
    admin token file. The code directory is deliberately not here: the
    worker must read object_sandbox.py, and the code is public anyway."""
    import object_namespace
    from object_versions import DEFAULT_DATA_DIR

    paths = [os.environ.get("DBBASIC_DATA_DIR", DEFAULT_DATA_DIR)]
    paths.extend(str(root) for root in object_namespace.get_object_roots())
    for key in ("DBBASIC_BACKUPS_DIR", "DBBASIC_ADMIN_TOKEN_FILE"):
        if os.environ.get(key):
            paths.append(os.environ[key])
    return paths


_PROTECTED_LOGGED: set[str] = set()


def protect_private_dirs() -> str | None:
    """Close the server's private paths to other users (mode 0700/0600)
    where they are open and ours; None when all are closed, otherwise why
    one cannot be. Checked before every user-object run, so a directory
    created later (umask 022) is closed before any worker could reach it."""
    import stat as stat_module

    for path in _private_paths():
        try:
            info = os.stat(path)
        except OSError:
            continue  # not there yet: nothing to reach
        if not info.st_mode & 0o007:
            continue
        mode = 0o700 if stat_module.S_ISDIR(info.st_mode) else 0o600
        if info.st_uid == os.getuid():
            try:
                os.chmod(path, mode)
            except OSError:
                pass
            else:
                if path not in _PROTECTED_LOGGED:
                    _PROTECTED_LOGGED.add(path)
                    print(f"[dbbasic] closed {path} to other users (mode {mode:o}) so sandboxed user code "
                          "cannot reach it", file=sys.stderr, flush=True)
                continue
        return (f"{path} is open to other users (mode {stat_module.S_IMODE(info.st_mode):o}) and this "
                f"server cannot close it; make it owned by the server user with mode {mode:o}")
    return None


_UDP_BY_ABI: dict[int, bool] = {}


def _landlock_mediates_udp(abi: int) -> bool:
    if abi < 4 or not sys.platform.startswith("linux"):
        return False
    if abi not in _UDP_BY_ABI:
        try:
            _fs, net, _scoped = _supported_rights(abi)
        except Exception:
            net = 0
        _UDP_BY_ABI[abi] = bool(net & ~(NET_BIND_TCP | NET_CONNECT_TCP))
    return _UDP_BY_ABI[abi]


def _udp_status(abi: int, launcher: dict[str, Any] | None) -> str:
    if launcher and launcher.get("netns"):
        return "blocked: each worker has its own empty network namespace"
    if launcher and launcher.get("inet_sockets") is False:
        return "blocked: IP sockets are not available to the launcher or its workers"
    if launcher and launcher.get("interfaces") == ["lo"]:
        return "loopback only: the launcher runs in a private network namespace"
    if _landlock_mediates_udp(abi):
        return "blocked: Landlock handles UDP on this kernel"
    return "NOT controlled: user code can send UDP datagrams (no network namespace; see runtime-contract.md)"


def isolation_status() -> dict[str, Any]:
    """Whether user objects can run here, how they are isolated, and why
    not. Cheap: one syscall, a cached launcher status, a few stats."""
    mode = isolation_mode()
    abi = landlock_abi()
    launcher = launcher_info()
    status = {
        "mode": mode,
        "available": False,
        "landlock_abi": abi,
        "uid_separation": launcher is not None,
        "sandbox_uid": launcher.get("sandbox_uid") if launcher else None,
        "network_namespace": bool(launcher and launcher.get("netns")),
        "udp": _udp_status(abi, launcher),
        "launcher_socket": launcher_socket(),
        "reason": "",
    }
    if mode == UNSAFE_DEV:
        if launcher is not None:
            protect_private_dirs()
        status.update(available=True, reason=(
            f"{ISOLATION_ENV}={UNSAFE_DEV}: user code runs WITHOUT the kernel wall (development only)"))
    elif launcher is None:
        status["reason"] = (
            f"no sandbox launcher answers at {launcher_socket()}; user objects run only as a separate OS user "
            "started by object_sandbox_launcher.py (docs/runtime-contract.md \"User Object Isolation\")")
    elif abi < MIN_LANDLOCK_ABI:
        found = "no Landlock" if abi == 0 else f"Landlock ABI {abi}"
        status["reason"] = (f"user objects need Landlock ABI >= {MIN_LANDLOCK_ABI} (Linux >= 6.7); "
                            f"this host has {found}")
    elif hasattr(os, "geteuid") and os.geteuid() == 0:
        status["reason"] = "user objects are not run while the server runs as root"
    else:
        problem = protect_private_dirs()
        if problem:
            status["reason"] = problem
        else:
            status["available"] = True
    return status


def is_user_code(object_id: str, path: Any = None) -> bool:
    """True for anything that looks like a user-namespace object. Fail closed:
    any ``u_<digits>_`` prefix, or a source under ``users/<uid>/``."""
    import object_runtime_helpers

    if isinstance(object_id, str) and object_runtime_helpers._user_namespace(object_id) is not None:
        return True
    if path is not None:
        from pathlib import Path

        return object_runtime_helpers._path_namespace(Path(path)) is not None
    return False


def scrubbed_env() -> dict[str, str]:
    env = {}
    for key, value in os.environ.items():
        if key in _ENV_ALLOW or key.startswith(_ENV_ALLOW_PREFIX):
            env[key] = value
    env.setdefault("PATH", "/usr/bin:/bin")
    return env


def _deny_paths() -> list[str]:
    from pathlib import Path

    import object_namespace
    from object_versions import DEFAULT_DATA_DIR

    paths = {os.path.dirname(os.path.realpath(__file__)), os.path.realpath(os.getcwd())}
    paths.add(os.path.realpath(os.environ.get("DBBASIC_DATA_DIR", DEFAULT_DATA_DIR)))
    for root in object_namespace.get_object_roots():
        paths.add(os.path.realpath(str(Path(root))))
    for key in ("DBBASIC_PACKAGES_DIR", "DBBASIC_ADMIN_TOKEN_FILE"):
        if os.environ.get(key):
            paths.add(os.path.realpath(os.environ[key]))
    return sorted(p for p in paths if p and p != "/")


def _boot_config() -> dict[str, Any]:
    memory_mb = int(_env_number(MEMORY_MB_ENV, DEFAULT_MEMORY_MB, minimum=64))
    return {
        "t": "boot",
        "mode": isolation_mode(),
        "min_abi": MIN_LANDLOCK_ABI,
        "server_uid": os.getuid() if hasattr(os, "getuid") else -1,
        "separated": launcher_info() is not None,
        "deny": _deny_paths(),
        "limits": {
            "cpu": int(_env_number(CPU_SECONDS_ENV, DEFAULT_CPU_SECONDS, minimum=1)),
            "as": memory_mb * 1024 * 1024,
            "nofile": int(_env_number(MAX_FILES_ENV, DEFAULT_MAX_OPEN_FILES, minimum=8)),
        },
    }


class _Worker:
    """One worker process: started by the launcher as the sandbox user when
    one answers, otherwise (``unsafe-dev`` only: isolation_status refuses
    the walled mode without a launcher) as a child of this process."""

    def __init__(self, config: dict[str, Any], launched: bool = False):
        self.config_key = json.dumps(config, sort_keys=True)
        self.process = None
        self.conn = None
        self.launched = launched
        if launched:
            self._start_launched()
        else:
            self._start_local()
        os.set_blocking(self.write_fd, False)
        self._buffer = bytearray()
        self.ready = False
        self.info: dict[str, Any] = {}
        # A boot message fits in the pipe buffer, so this never blocks.
        self.send(config, time.monotonic() + BOOT_TIMEOUT_SECONDS)

    def _start_local(self) -> None:
        import subprocess

        self.process = subprocess.Popen(
            [sys.executable, "-I", "-B", os.path.abspath(__file__), "--worker"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=scrubbed_env(),
            cwd="/",
            close_fds=True,
            start_new_session=True,
            bufsize=0,
        )
        self.pid = self.process.pid
        self.read_fd = self.process.stdout.fileno()
        self.write_fd = self.process.stdin.fileno()

    def _start_launched(self) -> None:
        """Hand the launcher the worker's ends of two pipes (SCM_RIGHTS);
        keep ours. The connection stays open for the worker's lifetime:
        closing it is how this process asks the launcher to kill it."""
        to_worker_r, to_worker_w = os.pipe()
        from_worker_r, from_worker_w = os.pipe()
        try:
            conn, reply = _launcher_call(
                {"v": _LAUNCHER_PROTOCOL, "op": "spawn", "env": scrubbed_env()},
                fds=(to_worker_r, from_worker_w),
            )
        except BaseException:
            for fd in (to_worker_w, from_worker_r):
                os.close(fd)
            raise
        finally:
            os.close(to_worker_r)
            os.close(from_worker_w)
        pid = reply.get("pid")
        if reply.get("ok") is not True or not isinstance(pid, int) or isinstance(pid, bool):
            conn.close()
            os.close(to_worker_w)
            os.close(from_worker_r)
            raise OSError(f"sandbox launcher refused: {str(reply.get('error') or 'malformed reply')[:200]}")
        conn.settimeout(None)
        self.conn = conn
        self.pid = pid
        self.read_fd = from_worker_r
        self.write_fd = to_worker_w

    def alive(self) -> bool:
        if self.process is not None:
            return self.process.poll() is None
        import select

        if self.conn is None:
            return False
        readable, _w, _x = select.select([self.conn], [], [], 0)
        return not readable  # the launcher only ever closes on its side when it is gone

    def send(self, message: dict[str, Any], deadline: float) -> None:
        import select

        view = memoryview(_encode(message))
        while view:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SandboxTimeout()
            _r, writable, _x = select.select([], [self.write_fd], [], remaining)
            if not writable:
                continue
            try:
                written = os.write(self.write_fd, view)
            except BlockingIOError:
                continue
            except (BrokenPipeError, OSError) as exc:
                raise _WorkerGone() from exc
            view = view[written:]

    def _fill(self, size: int, deadline: float) -> None:
        import select

        while len(self._buffer) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _SandboxTimeout()
            readable, _w, _x = select.select([self.read_fd], [], [], remaining)
            if not readable:
                continue
            chunk = os.read(self.read_fd, max(65536, size - len(self._buffer)))
            if not chunk:
                raise _WorkerGone()
            self._buffer.extend(chunk)

    def recv(self, deadline: float, max_bytes: int) -> dict[str, Any]:
        self._fill(4, deadline)
        (length,) = _LENGTH.unpack(bytes(self._buffer[:4]))
        if length > max_bytes:
            raise SandboxProtocolError(f"worker message of {length} bytes exceeds the {max_bytes}-byte limit")
        self._fill(4 + length, deadline)
        body = bytes(self._buffer[4:4 + length])
        del self._buffer[:4 + length]
        try:
            message = _from_wire(json.loads(body.decode("utf-8")))
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise SandboxProtocolError(f"worker sent malformed JSON: {type(exc).__name__}") from exc
        if not isinstance(message, dict) or not isinstance(message.get("t"), str):
            raise SandboxProtocolError("worker message is not an object with a type")
        return message

    def wait_ready(self, deadline: float) -> None:
        if self.ready:
            return
        message = self.recv(deadline, 65536)
        if message.get("t") == "boot_error":
            raise _BootRefused(str(message.get("message") or "worker refused to boot"))
        if message.get("t") != "ready":
            raise SandboxProtocolError("worker did not report ready")
        self.ready = True
        self.info = {k: v for k, v in message.items() if k != "t"}

    def kill(self) -> None:
        import signal

        if self.process is None:
            # The launcher kills and reaps the worker when its connection closes.
            if self.conn is not None:
                self.conn.close()
                self.conn = None
            for fd in (self.write_fd, self.read_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            self.write_fd = self.read_fd = -1
            return
        try:
            os.killpg(self.process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                self.process.kill()
            except OSError:
                pass
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass
        try:
            self.process.wait(timeout=5)
        except Exception:
            pass

    def exit_code(self) -> int | None:
        if self.process is None:
            return None  # the launcher reaps it; this process may not even signal it
        try:
            return self.process.wait(timeout=0.5)
        except Exception:
            return None


class _BootRefused(Exception):
    pass


class _SandboxPool:
    """Pre-started, already-sandboxed spares. Each serves ONE request.

    Spares are refilled by a background thread, never on the request path:
    starting one is a launcher round trip (~2-3 ms measured) that the caller
    used to wait for before its own request could run."""

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self._idle: list[_Worker] = []
        self._registered = False
        self._refilling = False
        self._generation = 0  # bumped by shutdown(): a refill in flight discards what it started

    def _target_size(self) -> int:
        return int(_env_number(POOL_SIZE_ENV, DEFAULT_POOL_SIZE, minimum=0))

    def acquire(self) -> _Worker:
        config = _boot_config()
        key = json.dumps(config, sort_keys=True)
        worker = None
        stale: list[_Worker] = []
        with self._lock:
            if not self._registered:
                import atexit

                atexit.register(self.shutdown)
                self._registered = True
            while self._idle:
                candidate = self._idle.pop(0)
                if candidate.config_key == key and candidate.alive():
                    worker = candidate
                    break
                stale.append(candidate)
        for old in stale:
            old.kill()
        if worker is None:
            worker = _Worker(config, launched=config["separated"])
        self._refill_in_background(config)
        return worker

    def _refill_in_background(self, config: dict[str, Any]) -> None:
        import threading

        with self._lock:
            if self._refilling or len(self._idle) >= self._target_size():
                return
            self._refilling = True
            generation = self._generation
        threading.Thread(target=self._replenish, args=(config, generation),
                         name="dbbasic-sandbox-refill", daemon=True).start()

    def _replenish(self, config: dict[str, Any], generation: int) -> None:
        try:
            while True:
                with self._lock:
                    if generation != self._generation or len(self._idle) >= self._target_size():
                        return
                try:
                    spare = _Worker(config, launched=config["separated"])
                except OSError:
                    return  # the next request starts its own worker and tries again
                with self._lock:
                    if generation == self._generation:
                        self._idle.append(spare)
                        continue
                spare.kill()
                return
        finally:
            with self._lock:
                if generation == self._generation:
                    self._refilling = False

    def shutdown(self) -> None:
        with self._lock:
            idle, self._idle = self._idle, []
            self._generation += 1
            self._refilling = False
        for worker in idle:
            worker.kill()


_POOL = _SandboxPool()


def shutdown() -> None:
    """Kill every pre-started spare (tests, server shutdown)."""
    _POOL.shutdown()


_REFUSAL_LOGGED: set[str] = set()


def _log_refusal(reason: str) -> None:
    if reason in _REFUSAL_LOGGED:
        return
    _REFUSAL_LOGGED.add(reason)
    print(f"[dbbasic] user objects refused: {reason}. Set {ISOLATION_ENV}={UNSAFE_DEV} "
          "only on a development machine.", file=sys.stderr, flush=True)


# -- helper dispatch --------------------------------------------------------

_STATE_OPS = frozenset({"get", "set", "increment", "delete", "delete_many", "update", "get_all", "reload"})
_LOG_OPS = frozenset({"log", "debug", "info", "warning", "error", "critical", "get_logs"})
_FILE_OPS = frozenset({"put", "get", "delete", "list", "exists"})
_SCHEDULE_OPS = frozenset({"schedule", "unschedule"})
_MAX_ERROR_TEXT = 64 * 1024


def _builtin_base(exc: BaseException) -> str:
    import builtins

    for cls in type(exc).__mro__:
        if getattr(builtins, cls.__name__, None) is cls:
            return cls.__name__
    return "RuntimeError"


class _Target:
    def __init__(self, object_id: str, path: Any, user: bool, base_dir: Any):
        self.object_id = object_id
        self.path = path
        self.user = user
        self.base_dir = base_dir
        self._state = None
        self._logger = None
        self._files = None

    def helper(self, name: str):
        import object_logs
        import object_runtime_helpers
        import object_state

        if name == "state":
            if self._state is None:
                self._state = object_state.ObjectStateManager(self.object_id, base_dir=self.base_dir)
            return self._state
        if name == "log":
            if self._logger is None:
                self._logger = object_logs.ObjectLogger(self.object_id, base_dir=self.base_dir)
            return self._logger
        if self._files is None:
            self._files = object_runtime_helpers.ObjectFileStore(self.object_id, base_dir=self.base_dir)
        return self._files


class _Session:
    """Everything the parent knows about one sandboxed execution."""

    def __init__(self, object_id: str, path: Any, base_dir: Any, identity: Any, deadline: float, max_bytes: int):
        self.base_dir = base_dir
        self.identity = identity
        self.deadline = deadline
        self.max_bytes = max_bytes
        self.calls = 0
        self.max_calls = int(_env_number(MAX_HELPER_CALLS_ENV, DEFAULT_MAX_HELPER_CALLS, minimum=1))
        self.targets = [_Target(object_id, path, True, base_dir)]

    def _payload(self, payload: Any) -> dict[str, Any]:
        """User code never chooses the identity a callee sees: it is the
        identity of the request that started the chain (or none)."""
        if not isinstance(payload, dict):
            raise TypeError("execute payload must be a dict")
        clean = dict(payload)
        clean.pop("_identity", None)
        if self.identity is not None:
            clean["_identity"] = self.identity
        return clean

    def handle(self, message: dict[str, Any]) -> dict[str, Any]:
        """Validate one helper call (protocol errors raise) and perform it
        (helper errors come back as a reply the worker re-raises)."""
        self.calls += 1
        if self.calls > self.max_calls:
            raise SandboxProtocolError(f"more than {self.max_calls} helper calls in one execution")
        helper = message.get("helper")
        op = message.get("op")
        handle = message.get("h")
        args = message.get("args")
        kwargs = message.get("kwargs")
        if not isinstance(op, str) or not isinstance(args, list) or not isinstance(kwargs, dict):
            raise SandboxProtocolError("malformed helper call")
        if not isinstance(handle, int) or isinstance(handle, bool) or not 0 <= handle < len(self.targets):
            raise SandboxProtocolError("helper call names an unknown object handle")
        if not all(isinstance(k, str) for k in kwargs):
            raise SandboxProtocolError("malformed helper call")
        allowed = {"state": _STATE_OPS, "log": _LOG_OPS, "files": _FILE_OPS,
                   "schedule": _SCHEDULE_OPS,
                   "runtime": frozenset({"load_object"}), "object": frozenset({"execute"})}.get(helper)
        if allowed is None or op not in allowed:
            raise SandboxProtocolError(f"unknown helper call {helper!r}.{op!r}")
        target = self.targets[handle]
        try:
            value = self._perform(target, helper, op, args, kwargs)
            _encode({"value": value})  # replies must cross the wire
        except SandboxProtocolError:
            raise
        except Exception as exc:
            return {"t": "reply", "ok": False,
                    "error": {"type": type(exc).__name__, "base": _builtin_base(exc),
                              "message": str(exc)[:_MAX_ERROR_TEXT]}}
        return {"t": "reply", "ok": True, "value": value}

    def _perform(self, target: _Target, helper: str, op: str, args: list, kwargs: dict) -> Any:
        if helper == "runtime":
            if len(args) != 1 or kwargs:
                raise TypeError("load_object takes one object id")
            return self._load(target, args[0])
        if helper == "object":
            if target is self.targets[0] or len(args) != 2 or kwargs:
                raise SandboxProtocolError("malformed execute call")
            return self._execute(target, args[0], args[1])
        if helper == "schedule":
            return self._schedule(target, op, args, kwargs)
        if not target.user:
            raise PermissionError(
                f"{target.object_id} is not in your namespace: a user object may only "
                "execute() a system object, not use its state, logs or files"
            )
        if helper == "state" and op == "update" and kwargs:
            raise TypeError("update(after_set=...) is not available to user objects")
        if helper == "state" and op in ("get_all", "reload") and (args or kwargs):
            raise TypeError(f"{op}() takes no arguments")
        return getattr(target.helper(helper), op)(*args, **kwargs)

    def _schedule(self, target: _Target, op: str, args: list, kwargs: dict) -> Any:
        """A user object may schedule only ITSELF: the object this session
        is running, never one it loaded (object_schedule holds the limits)."""
        import object_schedule

        if target is not self.targets[0]:
            raise ScheduleError("an object may only schedule its own methods")
        if kwargs:
            raise ScheduleError(f"{op}() takes positional arguments only")
        if op == "schedule":
            if len(args) != 2:
                raise ScheduleError("_schedule(interval_seconds, method_name) takes two arguments")
            row = object_schedule.schedule(target.object_id, args[1], args[0], base_dir=self.base_dir)
            return {key: row.get(key) for key in ("id", "method", "interval_seconds", "next_run", "status")}
        if len(args) > 1:
            raise ScheduleError("_unschedule(method_name=None) takes at most one argument")
        return object_schedule.unschedule(target.object_id, args[0] if args else None, base_dir=self.base_dir)

    def _load(self, caller: _Target, object_id: Any) -> dict[str, Any]:
        import object_runtime_helpers

        composer = object_runtime_helpers.ObjectComposer(caller.object_id, base_dir=self.base_dir)
        path = composer.resolve(object_id)
        user = is_user_code(object_id, path)
        self.targets.append(_Target(object_id, path, user, self.base_dir))
        return {"h": len(self.targets) - 1, "object_id": object_id}

    def _execute(self, target: _Target, method: Any, payload: Any) -> Any:
        import object_runtime_helpers

        if not isinstance(method, str):
            raise TypeError("execute method must be a string")
        payload = self._payload(payload)
        if target.user:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise _SandboxTimeout()
            with object_runtime_helpers.execution_frame(target.object_id):
                result = run_user_object(
                    target.object_id, target.path, method, payload,
                    base_dir=self.base_dir, timeout_seconds=remaining,
                    correlation_id=None, identity=self.identity,
                )
            return _unwrap(result)
        from python_object_runtime import PythonObject

        # A system object called from user code runs on the normal path, in
        # this process, with the identity of the request (never one the user
        # code wrote into the payload).
        return PythonObject(path=target.path, object_id=target.object_id, base_dir=self.base_dir).execute(method, payload)


def _unwrap(result) -> Any:
    """A nested call's value, or its failure re-raised under the callee's
    own error type name (as in-process composition would surface it)."""
    if result.ok:
        return result.result
    error = result.error
    name = error.type if error is not None and error.type.isidentifier() else "ObjectMethodExecutionError"
    raise type(name, (RuntimeError,), {})(error.message if error is not None else "object failed")


def _result(object_id, method, path, ok, value, error, started_at, started_perf, correlation_id):
    import object_execution

    return object_execution.ObjectExecutionResult(
        object_id=object_id,
        method=method,
        path=path,
        ok=ok,
        result=value,
        error=error,
        started_at=started_at,
        finished_at=_utc_timestamp(),
        duration_ms=round((time.perf_counter() - started_perf) * 1000, 3),
        correlation_id=correlation_id,
    )


def _error(error_type: str, message: str, traceback_text: str = ""):
    import object_execution

    return object_execution.ObjectExecutionError(type=error_type, message=message, traceback=traceback_text)


def default_timeout_seconds() -> float:
    return _env_number(TIMEOUT_ENV, DEFAULT_TIMEOUT_SECONDS, minimum=0.001)


def run_user_object(
    object_id: str,
    path: Any,
    method: str,
    payload: dict[str, Any],
    *,
    base_dir: Any,
    timeout_seconds: float | None = None,
    correlation_id: str | None = None,
    identity: Any = None,
    named_method: bool = False,
):
    """Run one user object method in a fresh sandboxed worker.

    Returns an ``ObjectExecutionResult`` shaped exactly as in-process
    execution would; refusals, timeouts and protocol violations are results
    too, never exceptions."""
    from pathlib import Path

    started_perf = time.perf_counter()
    started_at = _utc_timestamp()
    method = (method or "GET").strip()
    if not named_method:
        method = method.upper() or "GET"
    path = Path(path) if path is not None else None

    def fail(error_type: str, message: str, tb: str = ""):
        return _result(object_id, method, path, False, None, _error(error_type, message, tb),
                       started_at, started_perf, correlation_id)

    status = isolation_status()
    if not status["available"]:
        _log_refusal(status["reason"])
        return fail(ISOLATION_ERROR_TYPE, f"User objects cannot run on this server: {status['reason']}.")
    if path is None or not path.is_file():
        return fail("ObjectNotFoundError", f"Object not found: {object_id}")
    try:
        source = path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        return fail("ObjectLoadError", f"Failed to load object {object_id} from {path}: {type(exc).__name__}: {exc}")

    timeout = timeout_seconds if timeout_seconds and timeout_seconds > 0 else default_timeout_seconds()
    max_bytes = int(_env_number(MAX_MESSAGE_BYTES_ENV, DEFAULT_MAX_MESSAGE_BYTES, minimum=1024))
    deadline = time.monotonic() + timeout
    session = _Session(object_id, path, base_dir, identity, deadline, max_bytes)

    try:
        worker = _POOL.acquire()
    except OSError as exc:
        return fail(_WORKER_ERROR_TYPE, f"Failed to start a user-code worker: {type(exc).__name__}: {exc}")
    try:
        try:
            worker.wait_ready(min(deadline, time.monotonic() + BOOT_TIMEOUT_SECONDS))
        except _BootRefused as exc:
            _log_refusal(str(exc))
            return fail(ISOLATION_ERROR_TYPE, f"User objects cannot run on this server: {exc}.")
        worker.send({
            "t": "run",
            "object_id": object_id,
            "method": method,
            "named": bool(named_method),
            "path": str(path),
            "payload": payload,
            "source": source,
        }, deadline)
        while True:
            message = worker.recv(deadline, max_bytes)
            kind = message.get("t")
            if kind == "call":
                worker.send(session.handle(message), deadline)
                continue
            if kind != "result":
                raise SandboxProtocolError(f"unexpected worker message {kind!r}")
            return _result_message(message, object_id, method, path, started_at, started_perf, correlation_id)
    except _SandboxTimeout:
        return fail(_TIMEOUT_ERROR_TYPE, f"{method} timed out for object {object_id} after {timeout:g} seconds")
    except SandboxProtocolError as exc:
        print(f"[dbbasic] killed user-code worker for {object_id}: {exc}", file=sys.stderr, flush=True)
        return fail(PROTOCOL_ERROR_TYPE, f"Object worker for {object_id} broke the protocol and was stopped: {exc}")
    except (_WorkerGone, _BootRefused):
        return fail(_WORKER_ERROR_TYPE, f"Object worker exited without a result (exit code {worker.exit_code()})")
    except (TypeError, ValueError, RecursionError) as exc:  # payload that cannot cross the wire
        return fail(_WORKER_ERROR_TYPE, f"Request can't be sent to an object worker: {exc}")
    finally:
        worker.kill()


def _result_message(message, object_id, method, path, started_at, started_perf, correlation_id):
    ok = message.get("ok")
    if ok is True:
        return _result(object_id, method, path, True, message.get("result"), None,
                       started_at, started_perf, correlation_id)
    error = message.get("error")
    if ok is not False or not isinstance(error, dict):
        raise SandboxProtocolError("malformed result")
    fields = []
    for key in ("type", "message", "traceback"):
        value = error.get(key, "")
        if not isinstance(value, str):
            raise SandboxProtocolError("malformed result error")
        fields.append(value[:_MAX_ERROR_TEXT])
    if not fields[0].isidentifier():
        raise SandboxProtocolError("malformed result error type")
    return _result(object_id, method, path, False, None, _error(*fields),
                   started_at, started_perf, correlation_id)


def execute_request(request, path, *, base_dir, timeout_seconds: float | None = None):
    """``run_user_object`` for an ``ObjectExecutionRequest``."""
    payload = request.normalized_payload()
    return run_user_object(
        request.object_id, path, request.normalized_method(), payload,
        base_dir=base_dir, timeout_seconds=timeout_seconds,
        correlation_id=request.correlation_id, identity=payload.get("_identity"),
        named_method=bool(getattr(request, "named_method", False)),
    )


class SandboxedObject:
    """What ``_runtime.load_object`` returns to a *system* object asking for
    a user object: the managers are the real ones (the caller is trusted
    server code); ``execute`` crosses into the sandbox."""

    def __init__(self, path, object_id: str, base_dir):
        import object_logs
        import object_runtime_helpers
        import object_state
        from pathlib import Path

        self.path = Path(path)
        self.object_id = object_id
        self.base_dir = base_dir
        self.state_manager = object_state.ObjectStateManager(object_id, base_dir=base_dir)
        self.logger = object_logs.ObjectLogger(object_id, base_dir=base_dir)
        self.file_manager = object_runtime_helpers.ObjectFileStore(object_id, base_dir=base_dir)

    def execute(self, method: str, payload: dict[str, Any]) -> Any:
        import object_runtime_helpers

        with object_runtime_helpers.execution_frame(self.object_id):
            result = run_user_object(self.object_id, self.path, method, dict(payload or {}),
                                     base_dir=self.base_dir,
                                     identity=(payload or {}).get("_identity"))
        return _unwrap(result)


def _verdict(status: dict[str, Any]) -> str:
    if not status["available"]:
        return "user objects REFUSED: " + status["reason"]
    if status["mode"] == UNSAFE_DEV:
        return "user objects run WITHOUT the kernel wall (development only)"
    return (f"user objects run isolated: separate uid {status['sandbox_uid']}, Landlock ABI "
            f"{status['landlock_abi']}, network namespace {'yes' if status['network_namespace'] else 'no'}; "
            f"UDP {status['udp']}")


if __name__ == "__main__":
    if "--worker" in sys.argv[1:]:
        # Leave without interpreter teardown once the answer is sent: nothing
        # user code queued (atexit handlers, finalizers) runs after its
        # result, and the worker does not spend ~3 ms finalizing on the core
        # the server is waiting to be scheduled on (measured: that teardown
        # was most of a warm call's latency).
        code = 1
        try:
            code = _worker_main()
        finally:
            os._exit(code)
    if "--status" in sys.argv[1:]:
        # Operator check: can this host run user objects? Exit 0 = yes.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        status = isolation_status()
        status["verdict"] = _verdict(status)
        print(json.dumps(status, indent=2))
        raise SystemExit(0 if status["available"] else 1)
    print("usage: python object_sandbox.py --worker | --status", file=sys.stderr)
    raise SystemExit(2)
