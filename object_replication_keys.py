"""Replication keys (`drk_`): a read-only secret a follower box presents to
pull the replication journal, a snapshot or a digest from the primary.

A follower holds a long-lived secret in a file and presents it every few
seconds. It must not be the admin token (a leaked follower config would then
be root on the primary), a user's session or an API key. A replication key
is narrower than all of them:

- it is accepted on the `/replication/` routes and nowhere else: on every
  other route it is refused (401) before the route runs, valid or not;
- it reads, and only the collections and streams it was issued for (its
  scope). `@device_tokens` (the device-token stream: hashes and
  revocations) is readable only by a key that names it;
- it is nobody: it confers no user, no role and no permission subject, is
  never looked up as a session and is never forwarded to an identity
  source.

Posture, the same as object_device_tokens and object_api_keys:

- Rows live in an owner-only TSV under `identity/` (`0600`), which portable
  backups leave out with the rest of `identity/`.
- Only the hash is stored (`sha256:<hex>`, object_identity.hash_token). The
  raw key exists once, in the issue response.
- Comparison is constant-time (`hmac.compare_digest`), and every row is
  compared, so the time taken does not say where a match was.
- Issued and revoked only through the admin gate. A revoked row is kept as
  a tombstone: its `key_id` is never reused and the list shows when it was
  revoked.
- Fail closed: a store that cannot be read raises (the caller answers 503,
  never "no credential"); a hash that appears on any revoked row is revoked,
  whatever another row says.

What bounds the file: a row is added only by an administrator, one per
issue; at most MAX_ACTIVE_KEYS are active and MAX_ROWS exist at all (issue
refuses past either). `last_used_at` is rewritten at most once an hour per
key.

This module does not touch the journal: keys are local to the box that
issued them and are not replicated. A promoted follower issues its own.

Standard library only.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import fcntl
import hashlib
import hmac
import os
import re
import secrets
import stat
import tempfile
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

import object_identity
from object_versions import DEFAULT_DATA_DIR

IDENTITY_DIR = "identity"
KEYS_FILE = "replication_keys.tsv"
KEY_FIELDS = ("key_id", "key_hash", "name", "collections", "created_at", "last_used_at",
              "revoked_at")

TOKEN_PREFIX = "drk_"
_TOKEN_BYTES = 20  # 160 bits: exactly 32 base32 characters, no padding
_TOKEN_RE = re.compile(r"drk_[a-z2-7]{32}")
_KEY_ID_RE = re.compile(r"rk_[0-9a-f]{16}")
LAST_USED_INTERVAL = timedelta(hours=1)

DEVICE_TOKENS_STREAM = "@device_tokens"
_COLLECTION_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
MAX_NAME_LENGTH = 64
MAX_COLLECTIONS = 64
MAX_ACTIVE_KEYS = 100
MAX_ROWS = 1000

REASON_OK = "ok"
REASON_MALFORMED = "malformed"
REASON_UNKNOWN = "unknown"
REASON_REVOKED = "revoked"

_FILE_LOCKS: dict[Path, threading.Lock] = {}
_FILE_LOCKS_LOCK = threading.Lock()


class InvalidReplicationKeyError(ValueError):
    """An issue request that cannot be used (a bad name or scope)."""


class KeyLimitReached(Exception):
    """Issuing would pass MAX_ACTIVE_KEYS or MAX_ROWS."""


@dataclass(frozen=True)
class ReplicationKeyRow:
    key_id: str
    key_hash: str
    name: str
    collections: tuple[str, ...]
    created_at: str
    last_used_at: str
    revoked_at: str

    @property
    def active(self) -> bool:
        return not self.revoked_at

    def public(self) -> dict[str, Any]:
        """Safe metadata: never the key or its hash."""
        return {
            "key_id": self.key_id,
            "name": self.name,
            "collections": list(self.collections),
            "created_at": self.created_at,
            "last_used_at": self.last_used_at or None,
            "revoked_at": self.revoked_at or None,
        }


@dataclass(frozen=True)
class ReplicationKeyCheck:
    """The outcome of check_key. `key_id`, `name` and `collections` are set
    only when the key is good; `hash_prefix` (at most 8 hex characters) is
    all a log line may carry about what was presented."""

    reason: str
    hash_prefix: str
    key_id: str | None = None
    name: str = ""
    collections: frozenset[str] = frozenset()

    @property
    def ok(self) -> bool:
        return self.reason == REASON_OK and self.key_id is not None


def presented_hash_prefix(token: object) -> str:
    """The first 8 hex characters of the hash of whatever was presented."""
    return hashlib.sha256(str(token).encode("utf-8", "surrogatepass")).hexdigest()[:8]


def looks_like_replication_key(token: object) -> bool:
    """True for anything this box must treat as its own replication
    credential. Deliberately wider than a well-formed key (case and
    surrounding space ignored): a mistyped replication key is still one, and
    it is refused here, never tried as anything else."""
    return isinstance(token, str) and token.strip()[: len(TOKEN_PREFIX)].lower() == TOKEN_PREFIX


def new_key() -> str:
    body = base64.b32encode(secrets.token_bytes(_TOKEN_BYTES)).decode("ascii").rstrip("=").lower()
    return TOKEN_PREFIX + body


def valid_key_id(key_id: object) -> bool:
    return isinstance(key_id, str) and _KEY_ID_RE.fullmatch(key_id) is not None


def normalize_name(name: object) -> str:
    """A label for the operator (which box holds this key): 1 to 64
    printable characters. It grants nothing and need not be unique."""
    if not isinstance(name, str) or not name.strip():
        raise InvalidReplicationKeyError("name is required")
    text = name.strip()
    if len(text) > MAX_NAME_LENGTH:
        raise InvalidReplicationKeyError(f"name must be at most {MAX_NAME_LENGTH} characters")
    if not text.isprintable():
        raise InvalidReplicationKeyError("name must be printable characters only")
    return text


def normalize_collections(collections: object) -> tuple[str, ...]:
    """The scope: a non-empty list of collection names, and `@device_tokens`
    when the key may read the device-token stream. Sorted, no duplicates.
    There is no wildcard: a key reads what it names and nothing else."""
    if not isinstance(collections, (list, tuple)) or not collections:
        raise InvalidReplicationKeyError(
            "collections is required: a list of the collection names this key may read "
            f"(and {DEVICE_TOKENS_STREAM} for the device-token stream)")
    names: set[str] = set()
    for item in collections:
        if not isinstance(item, str) or not (
                item == DEVICE_TOKENS_STREAM or _COLLECTION_NAME_RE.fullmatch(item)):
            shown = item if isinstance(item, str) and len(item) <= 80 else type(item).__name__
            raise InvalidReplicationKeyError(
                f"{shown!r} is not a collection name (letters, digits and underscores, 1 to 64 "
                f"characters) or {DEVICE_TOKENS_STREAM}")
        names.add(item)
    if len(names) > MAX_COLLECTIONS:
        raise InvalidReplicationKeyError(f"a key names at most {MAX_COLLECTIONS} collections")
    return tuple(sorted(names))


def keys_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    root = Path(base_dir) / IDENTITY_DIR
    path = root / KEYS_FILE
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise ValueError("Replication keys path escapes identity directory") from exc
    return path


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# --- store operations -------------------------------------------------------

def issue_key(
    name: object,
    collections: object,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> tuple[ReplicationKeyRow, str]:
    """Issue a key. Returns (row, RAW KEY): the only time the key exists."""
    label = normalize_name(name)
    scope = normalize_collections(collections)
    raw_key = new_key()
    stamp = _format_timestamp(now or _now())
    path = keys_path(base_dir)
    with _write_lock(path):
        rows = _read_rows(path)
        if len(rows) >= MAX_ROWS or sum(1 for row in rows if row.active) >= MAX_ACTIVE_KEYS:
            raise KeyLimitReached(
                f"at most {MAX_ACTIVE_KEYS} active replication keys ({MAX_ROWS} including "
                "revoked ones); revoke one that is no longer used")
        taken = {row.key_id for row in rows}
        key_id = "rk_" + secrets.token_hex(8)
        while key_id in taken:  # pragma: no cover - 64 random bits
            key_id = "rk_" + secrets.token_hex(8)
        row = ReplicationKeyRow(
            key_id=key_id, key_hash=object_identity.hash_token(raw_key), name=label,
            collections=scope, created_at=stamp, last_used_at="", revoked_at="")
        _write_rows(path, [*rows, row])
    return row, raw_key


def list_keys(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """Every key as safe metadata, revoked ones included, oldest first."""
    return [row.public() for row in _read_rows(keys_path(base_dir))]


def revoke_key(
    key_id: object,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> ReplicationKeyRow | None:
    """Revoke a key by its id (kept as a tombstone). Returns the row, or
    None when there is no such key. Revoking a revoked key changes nothing
    and returns it: its first revoked_at stands."""
    if not valid_key_id(key_id):
        return None
    stamp = _format_timestamp(now or _now())
    path = keys_path(base_dir)
    with _write_lock(path):
        rows = _read_rows(path)
        found = None
        changed = False
        updated: list[ReplicationKeyRow] = []
        for row in rows:
            if row.key_id == key_id:
                if row.active:
                    row = replace(row, revoked_at=stamp)
                    changed = True
                found = row
            updated.append(row)
        if changed:
            _write_rows(path, updated)
    return found


def check_key(
    token: object,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> ReplicationKeyCheck:
    """Is `token` a live replication key? Never raises for a bad key; raises
    OSError/ValueError when the store cannot be read (the caller fails
    closed). Writes last_used_at at most once an hour per key, best effort."""
    text = token if isinstance(token, str) else ""
    prefix = presented_hash_prefix(text)
    if not _TOKEN_RE.fullmatch(text):
        return ReplicationKeyCheck(REASON_MALFORMED, prefix)
    presented = object_identity.hash_token(text)
    path = keys_path(base_dir)
    found = None
    revoked = False
    for row in _read_rows(path):
        # Every row is compared, so the time taken does not say where the
        # match was. A hash on ANY revoked row is revoked (fail closed, even
        # against a hand-edited file holding the hash twice).
        if hmac.compare_digest(row.key_hash.encode("utf-8"), presented.encode("utf-8")):
            found = row
            revoked = revoked or not row.active
    if found is None:
        return ReplicationKeyCheck(REASON_UNKNOWN, prefix)
    if revoked:
        return ReplicationKeyCheck(REASON_REVOKED, prefix)
    moment = now or _now()
    last = _parse_timestamp(found.last_used_at) if found.last_used_at else None
    if last is None or moment - last >= LAST_USED_INTERVAL:
        _touch(path, presented, moment)
    return ReplicationKeyCheck(REASON_OK, prefix, found.key_id, found.name,
                               frozenset(found.collections))


def _touch(path: Path, key_hash: str, moment: datetime) -> None:
    """Record last_used_at; a failed write never decides an answer."""
    stamp = _format_timestamp(moment)
    try:
        with _write_lock(path):
            changed = False
            updated: list[ReplicationKeyRow] = []
            for row in _read_rows(path):
                if row.key_hash == key_hash and row.active:
                    last = _parse_timestamp(row.last_used_at) if row.last_used_at else None
                    if last is None or moment - last >= LAST_USED_INTERVAL:
                        row = replace(row, last_used_at=stamp)
                        changed = True
                updated.append(row)
            if changed:
                _write_rows(path, updated)
    except (OSError, ValueError):
        pass


# --- file IO ------------------------------------------------------------------

def _thread_lock(path: Path) -> threading.Lock:
    resolved = path.resolve(strict=False)
    with _FILE_LOCKS_LOCK:
        lock = _FILE_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[resolved] = lock
        return lock


@contextlib.contextmanager
def _write_lock(path: Path) -> Iterator[None]:
    """One writer at a time, across threads and worker processes. Readers
    need no lock (a write is an atomic rename)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock(path):
        lock_path = path.with_suffix(path.suffix + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _read_rows(path: Path) -> list[ReplicationKeyRow]:
    """The rows as stored. A row this module could not have written (no id,
    no hash, or a scope that is not a list of names) raises ValueError
    rather than being skipped: skipping a damaged tombstone would be a way
    to un-revoke a key, so a damaged store answers nobody."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    _tighten(path)
    rows: list[ReplicationKeyRow] = []
    reader = csv.DictReader(text.splitlines(), delimiter="\t")
    if tuple(reader.fieldnames or ()) != KEY_FIELDS:
        raise ValueError("the replication keys file does not start with its header")
    for raw in reader:
        # A short row would read as "never revoked" (its revoked_at is
        # missing, not empty), and a long one holds something this module
        # did not write. Neither is a row; neither is skipped.
        if None in raw or any(value is None for value in raw.values()):
            raise ValueError("the replication keys file holds a row with the wrong number "
                             "of columns")
        key_id = (raw.get("key_id") or "").strip()
        key_hash = (raw.get("key_hash") or "").strip()
        scope = tuple(part for part in (raw.get("collections") or "").split(",") if part)
        if (not valid_key_id(key_id) or not key_hash.startswith("sha256:") or not scope
                or any(part != DEVICE_TOKENS_STREAM and not _COLLECTION_NAME_RE.fullmatch(part)
                       for part in scope)):
            raise ValueError("the replication keys file holds a row that cannot be read")
        rows.append(ReplicationKeyRow(
            key_id=key_id, key_hash=key_hash, name=(raw.get("name") or "").strip(),
            collections=scope, created_at=(raw.get("created_at") or "").strip(),
            last_used_at=(raw.get("last_used_at") or "").strip(),
            revoked_at=(raw.get("revoked_at") or "").strip(),
        ))
    return rows


_TIGHTEN_REPORTED: set[tuple[str, str]] = set()


def _tighten(path: Path) -> None:
    """Put the key file back to owner-only when a read finds it open to the
    group or to everyone (a hand edit, a copy, a restore), and take away
    group and world WRITE on its directory (whoever can write there can swap
    the file). Repaired, not refused: refusing would let one careless
    `chmod` lock every follower out. Each repair is one ops-log line; one
    that fails (not the owner) is said once per process.

    The directory keeps its read bits: `identity/` is shared with the user
    and session stores, which create it under the umask, and the files in
    it are each owner-only."""
    for target, forbidden, what in ((path, 0o077, "file"), (path.parent, 0o022, "directory")):
        try:
            mode = stat.S_IMODE(os.stat(target).st_mode)
            if not mode & forbidden:
                continue
            wanted = mode & ~forbidden
            outcome = "repaired"
            try:
                os.chmod(target, wanted)
            except OSError:
                outcome = "could_not_repair"
        except OSError:
            continue
        key = (str(target), outcome)
        if outcome != "repaired" and key in _TIGHTEN_REPORTED:
            continue
        _TIGHTEN_REPORTED.add(key)
        try:
            import object_ops_log

            object_ops_log.append_event(
                object_ops_log.AUTH,
                {"event": "replication_keys_mode_" + outcome, "identifier": what,
                 "auth_method": "replication_key",
                 "label": f"was={mode:04o} now={wanted if outcome == 'repaired' else mode:04o}"},
                base_dir=path.parent.parent)
        except Exception:  # noqa: BLE001 - the repair is the point; the line is extra
            pass


def _write_rows(path: Path, rows: Iterable[ReplicationKeyRow]) -> None:
    """Atomic replace. The temp file is created 0600 (mkstemp), never under
    the umask first: the hashes are never readable by anyone else."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=KEY_FIELDS, delimiter="\t")
            writer.writeheader()
            for row in rows:
                writer.writerow({
                    "key_id": row.key_id, "key_hash": row.key_hash, "name": row.name,
                    "collections": ",".join(row.collections), "created_at": row.created_at,
                    "last_used_at": row.last_used_at, "revoked_at": row.revoked_at,
                })
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise
