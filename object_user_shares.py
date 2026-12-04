"""Who a user object is shared with: the owner's own list, kept outside the policy.

A user object ``u_<id>_<name>`` is reached by user ``<id>`` and the operator
and nobody else (the owner rule, docs/http-api-contract.md "User objects").
A share is the one exception: the owner names another user id and the HTTP
methods that user may call, and the routes that run the object then admit
that user for those methods. Design and reference: docs/user-object-sharing.md.

WHY A STORE OF ITS OWN, and not one of the things that already existed:

- Policy rules naming the ``object_id``. Only the operator can save the
  policy, so the owner could never share anything herself; and the policy is
  one operator-reviewed document (warnings, DRON, stored-policy checks) that
  user-written grants would have to be merged into and kept out of the
  operator's diff. The engine still reads such a rule; no route does.
- The ``record_shares`` collection (app-share, ``/api/share``). It is an
  optional package, and it is a collection: an operator's wide rule
  (``registered`` create with no collection) would let any signed-in user
  write a grant row and so open any user's object, and a wide read rule
  would list every share (which object ids exist, who uses them). That is
  the hole a simulated attacker found the week this was written -- a wide
  rule reaching every user's objects -- and a store no policy rule can read
  or write cannot reopen it.

So: one JSON file per owner under ``<data>/object_shares/owners/``, written
only by this module, which the server calls only after it has established
that the caller owns the object (or is the operator).

A share names a USER ID and nothing wider. No role, no account, no
``registered``, no ``public``: the owner cannot see who holds a role or
belongs to an account, and "everybody" is how the hole above happened. The id
is not checked against any user list: the box often has none (identity
sources), and refusing unknown ids would tell any signed-in user which ids
exist. A share to an id nobody holds grants nothing until somebody does.

ONE SPELLING PER OBJECT. ``u_01_book`` resolves to the same source file as
``u_1_book``, and on a filesystem that ignores case so does ``u_1_BOOK``. A
share is kept and looked up under one id only. This module refuses the
leading-zero spellings itself (any id that is not ``u_<id without leading
zeros>_<name>``) and matches ids as exact strings; it cannot see the
filesystem, so the CALLER passes the id spelled as the source file is on
disk (object_server._user_object_disk_id) and nothing else. Shares stored
under an alias did not show in the owner's list of the object and outlived
its destroy.

BOUNDS. At most MAX_GRANTEES_PER_OBJECT grantees per object, and an owner has
at most DBBASIC_USER_MAX_OBJECTS objects, so an owner's file is bounded. The
audit trail (who shared what with whom, and who took it back) is one file
per owner, ``audit/<owner>.jsonl``, keeping its newest AUDIT_MAX_ROWS rows:
an owner granting and revoking in a loop pushes out only their own history.
It is not the ops log, because the login lockout counts failures out of the
ops log's capped window and such a loop must not be able to push those out.

READS FAIL CLOSED: a missing, unreadable or malformed file is "shared with
nobody". Writes refuse to replace a file they could not read.

No I/O besides the data directory; standard library only.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import object_identity_sources
from object_namespace import parse_user_object_id
from object_versions import DEFAULT_DATA_DIR

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

SHARES_DIR = "object_shares"
OWNERS_DIR = "owners"
AUDIT_DIR = "audit"
STORE_VERSION = 1

# The object's own HTTP-style methods, in the order they are reported.
METHODS = ("GET", "POST", "PUT", "DELETE")
DEFAULT_METHODS = ("GET",)
MAX_GRANTEES_PER_OBJECT = 50
AUDIT_MAX_ROWS = 1000  # per owner
HISTORY_LIMIT = 50

GRANT = "grant"
REVOKE = "revoke"
OBJECT_DESTROYED = "object_destroyed"

_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_CACHE: dict[str, tuple[tuple[int, int, int], dict[str, dict[str, dict[str, Any]]]]] = {}
_CACHE_MAX = 4096


class InvalidShareError(ValueError):
    """The share asked for is not one this store keeps."""


class ShareLimitError(InvalidShareError):
    """The object already has MAX_GRANTEES_PER_OBJECT grantees."""


class ShareStoreError(OSError):
    """An owner's share file exists and cannot be read; nothing was written."""


def normalize_methods(value: Any) -> tuple[str, ...]:
    """The methods of a share, upper-cased, in METHODS order, no repeats.

    None means the default (GET only): the least a share can grant, so a
    grantee can read what the object answers and cannot post to it unless
    the owner says so.
    """
    if value is None:
        return DEFAULT_METHODS
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise InvalidShareError(f"methods must be a list drawn from {', '.join(METHODS)}")
    names = set()
    for item in value:
        if not isinstance(item, str) or item.strip().upper() not in METHODS:
            raise InvalidShareError(f"methods must be a list drawn from {', '.join(METHODS)}")
        names.add(item.strip().upper())
    if not names:
        raise InvalidShareError("methods must name at least one method; revoke the share instead")
    return tuple(method for method in METHODS if method in names)


def canonical_object_id(object_id: str) -> str | None:
    """`u_<id>_<name>` with the id's leading zeros removed; None when the id
    is not a user object's."""
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return None
    return f"u_{parsed[0]}_{parsed[1]}"


def _owner_of(object_id: str) -> str:
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        raise InvalidShareError("only a user object (u_<id>_<name>) can be shared this way")
    if canonical_object_id(object_id) != object_id:
        raise InvalidShareError(
            f"shares are kept under the object's own id: {canonical_object_id(object_id)}")
    return str(parsed[0])


def _grantee(owner: str, user_id: Any) -> str:
    grantee = object_identity_sources.normalize_user_id(user_id)
    if grantee is None:
        raise InvalidShareError("user_id must be a positive whole number: the id of one user")
    if grantee == owner:
        raise InvalidShareError("user_id names the object's owner, who already has it")
    return grantee


def _owner_file(owner: str, base_dir: Path | str) -> Path:
    # `owner` is digits only (parse_user_object_id / normalize_user_id), so
    # the name cannot leave the directory.
    return Path(base_dir) / SHARES_DIR / OWNERS_DIR / f"{int(owner)}.json"


def audit_path(owner: Any, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """One owner's audit trail. `owner` is a user id (digits)."""
    return Path(base_dir) / SHARES_DIR / AUDIT_DIR / f"{int(owner)}.jsonl"


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """One writer at a time per file: a thread lock, and an flock on
    `<file>.lock` for other processes on the same data directory."""
    key = str(path)
    with _GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.Lock())
    with thread_lock:
        handle = None
        if fcntl is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path.with_name(path.name + ".lock"), "a")
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if handle is not None:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()


def _parse(text: str) -> dict[str, dict[str, dict[str, Any]]]:
    """An owner file's `objects` map, or ValueError when it is not one.

    Every entry is validated on the way in: a file edited by hand into
    something else must not grant by accident.
    """
    payload = json.loads(text)
    if not isinstance(payload, dict) or not isinstance(payload.get("objects"), dict):
        raise ValueError("share file is not an object with an 'objects' map")
    objects: dict[str, dict[str, dict[str, Any]]] = {}
    for object_id, grantees in payload["objects"].items():
        if canonical_object_id(object_id) != object_id or not isinstance(grantees, dict):
            raise ValueError("share file names something that is not a user object's own id")
        clean: dict[str, dict[str, Any]] = {}
        for grantee, entry in grantees.items():
            if object_identity_sources.normalize_user_id(grantee) != grantee:
                raise ValueError("share file names a grantee that is not a user id")
            if not isinstance(entry, dict):
                raise ValueError("share entry is not an object")
            clean[grantee] = {
                "methods": list(normalize_methods(entry.get("methods"))),
                "granted_at": str(entry.get("granted_at") or ""),
                "granted_by": str(entry.get("granted_by") or ""),
            }
        if clean:
            objects[object_id] = clean
    return objects


def _read(path: Path, *, strict: bool) -> dict[str, dict[str, dict[str, Any]]]:
    """The owner file's shares. `strict` False (every access decision): any
    failure is "no shares". `strict` True (before a write): a file that is
    there and unreadable raises, so it is never replaced by an empty one."""
    key = str(path)
    try:
        info = os.stat(key)
    except FileNotFoundError:
        _CACHE.pop(key, None)
        return {}
    except OSError as exc:
        if strict:
            raise ShareStoreError(f"share store unreadable: {exc}") from exc
        return {}
    stamp = (info.st_mtime_ns, info.st_size, info.st_ino)
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    try:
        with open(key, encoding="utf-8") as handle:
            objects = _parse(handle.read())
    except (OSError, ValueError) as exc:
        if strict:
            raise ShareStoreError(f"share store unreadable: {exc}") from exc
        return {}
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.clear()
    _CACHE[key] = (stamp, objects)
    return objects


def _write(path: Path, objects: dict[str, dict[str, dict[str, Any]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    _CACHE.pop(str(path), None)
    if not objects:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        return
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump({"version": STORE_VERSION, "objects": objects}, handle, sort_keys=True, indent=1)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _timestamp(now: datetime | None = None) -> str:
    moment = now or datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _audit(
    event: str,
    *,
    object_id: str,
    owner: str,
    grantee: str,
    methods: list[str] | tuple[str, ...],
    actor: str,
    correlation_id: str | None,
    base_dir: Path | str,
    now: datetime | None = None,
) -> None:
    """One row per change. Best effort after the change itself is stored: a
    share the owner was told is revoked must be revoked even when the log
    cannot be written, and the store's own `granted_by` / `granted_at` still
    say who made each share that stands."""
    entry = {
        "timestamp": _timestamp(now),
        "event": event,
        "object_id": object_id,
        "owner_user_id": owner,
        "user_id": grantee,
        "methods": list(methods),
        "actor": actor,
    }
    if correlation_id:
        entry["correlation_id"] = correlation_id
    path = audit_path(owner, base_dir)
    try:
        with _locked(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n")
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > AUDIT_MAX_ROWS:
                temp = path.with_name(f".{path.name}.tmp")
                temp.write_text("\n".join(lines[-AUDIT_MAX_ROWS:]) + "\n", encoding="utf-8")
                temp.replace(path)
    except OSError:
        pass


def _share_payload(grantee: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "user_id": grantee,
        "methods": list(entry["methods"]),
        "granted_at": entry["granted_at"],
        "granted_by": entry["granted_by"],
    }


def allowed_methods(
    object_id: str, user_id: Any, *, base_dir: Path | str = DEFAULT_DATA_DIR
) -> frozenset[str]:
    """The methods `user_id` may call on `object_id` through a share.

    Empty for anything that is not exactly a stored share: not a user
    object, not a user id, the owner themself (who needs none), no file, a
    file that cannot be read. Reads the owner's share file only, never the
    object, so the answer and its timing say nothing about whether the
    object exists.
    """
    parsed = parse_user_object_id(object_id)
    grantee = object_identity_sources.normalize_user_id(user_id)
    if parsed is None or grantee is None or grantee == str(parsed[0]):
        return frozenset()
    if canonical_object_id(object_id) != object_id:
        return frozenset()
    entry = _read(_owner_file(str(parsed[0]), base_dir), strict=False).get(object_id, {}).get(grantee)
    return frozenset(entry["methods"]) if entry else frozenset()


def list_shares(object_id: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """Everyone `object_id` is shared with, lowest user id first."""
    owner = _owner_of(object_id)
    grantees = _read(_owner_file(owner, base_dir), strict=False).get(object_id, {})
    return [_share_payload(grantee, grantees[grantee]) for grantee in sorted(grantees, key=int)]


def grant(
    object_id: str,
    user_id: Any,
    methods: Any = None,
    *,
    actor: str,
    correlation_id: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Share `object_id` with one user, or replace that user's methods.

    The caller has already established that `actor` owns the object or is
    the operator; this module cannot know. Raises InvalidShareError (bad id
    or methods), ShareLimitError, ShareStoreError.
    """
    owner = _owner_of(object_id)
    grantee = _grantee(owner, user_id)
    clean_methods = list(normalize_methods(methods))
    path = _owner_file(owner, base_dir)
    with _locked(path):
        objects = {key: dict(value) for key, value in _read(path, strict=True).items()}
        grantees = objects.setdefault(object_id, {})
        if grantee not in grantees and len(grantees) >= MAX_GRANTEES_PER_OBJECT:
            raise ShareLimitError(
                f"an object can be shared with at most {MAX_GRANTEES_PER_OBJECT} users"
            )
        entry = {
            "methods": clean_methods,
            "granted_at": _timestamp(now),
            "granted_by": str(actor),
        }
        grantees[grantee] = entry
        _write(path, objects)
    _audit(GRANT, object_id=object_id, owner=owner, grantee=grantee, methods=clean_methods,
           actor=str(actor), correlation_id=correlation_id, base_dir=base_dir, now=now)
    return _share_payload(grantee, entry)


def revoke(
    object_id: str,
    user_id: Any,
    *,
    actor: str,
    correlation_id: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> bool:
    """Take one user's share away. False when there was none."""
    owner = _owner_of(object_id)
    grantee = _grantee(owner, user_id)
    path = _owner_file(owner, base_dir)
    with _locked(path):
        objects = {key: dict(value) for key, value in _read(path, strict=True).items()}
        grantees = objects.get(object_id, {})
        entry = grantees.pop(grantee, None)
        if entry is None:
            return False
        if not grantees:
            objects.pop(object_id, None)
        _write(path, objects)
    _audit(REVOKE, object_id=object_id, owner=owner, grantee=grantee, methods=entry["methods"],
           actor=str(actor), correlation_id=correlation_id, base_dir=base_dir, now=now)
    return True


def remove_object(
    object_id: str,
    *,
    actor: str,
    correlation_id: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> int:
    """Drop every share of an object that is being destroyed; how many.

    Without this, an object created later under the same name would be born
    shared with whoever the old one was shared with.
    """
    owner = _owner_of(object_id)
    path = _owner_file(owner, base_dir)
    with _locked(path):
        objects = {key: dict(value) for key, value in _read(path, strict=True).items()}
        grantees = objects.pop(object_id, None)
        if not grantees:
            return 0
        _write(path, objects)
    for grantee in sorted(grantees, key=int):
        _audit(OBJECT_DESTROYED, object_id=object_id, owner=owner, grantee=grantee,
               methods=grantees[grantee]["methods"], actor=str(actor),
               correlation_id=correlation_id, base_dir=base_dir, now=now)
    return len(grantees)


def shared_with(user_id: Any, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict[str, list[str]]:
    """object_id -> methods for every object shared with `user_id`.

    Reads every owner's share file (each cached until it changes): one stat
    per owner who shares anything. Used for the grantee's object listing
    only, never for an access decision.
    """
    grantee = object_identity_sources.normalize_user_id(user_id)
    if grantee is None:
        return {}
    root = Path(base_dir) / SHARES_DIR / OWNERS_DIR
    try:
        names = sorted(name for name in os.listdir(root) if name.endswith(".json") and name[:-5].isdigit())
    except OSError:
        return {}
    found: dict[str, list[str]] = {}
    for name in names:
        owner = str(int(name[:-5]))
        for object_id, grantees in _read(root / name, strict=False).items():
            entry = grantees.get(grantee)
            # A file is believed only about its own owner's objects.
            if entry and _owner_of(object_id) == owner:
                found[object_id] = list(entry["methods"])
    return found


def all_shares(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict[str, list[str]]:
    """object_id -> grantee ids, for the operator's object listing."""
    root = Path(base_dir) / SHARES_DIR / OWNERS_DIR
    try:
        names = sorted(name for name in os.listdir(root) if name.endswith(".json") and name[:-5].isdigit())
    except OSError:
        return {}
    found: dict[str, list[str]] = {}
    for name in names:
        owner = str(int(name[:-5]))
        for object_id, grantees in _read(root / name, strict=False).items():
            if _owner_of(object_id) == owner:
                found[object_id] = sorted(grantees, key=int)
    return found


def history(
    object_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    limit: int = HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    """The newest audit rows about one object, newest first."""
    owner = _owner_of(object_id)
    try:
        lines = audit_path(owner, base_dir).read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("object_id") == object_id:
            rows.append(row)
            if len(rows) >= limit:
                break
    return rows
