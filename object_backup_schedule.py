"""Scheduled backups that leave the box, and the restore test that proves them.

Losing data is the one failure this server cannot apologise for. Before
this module there were restore points before package upgrades and a backup
CLI, and both wrote into the data directory's own disk: a dead disk or a
deleted VM took the backups with it, and nothing had ever shown that any
archive restored. This module is the other half, and it is OFF until an
operator names a destination (DBBASIC_BACKUP_DESTINATION).

What one run does (`run_backup`, driven by object_daemon on an interval,
or by `POST /admin/backups/scheduled` / `python -m object_backup_schedule
run`):

1. **Refuses a destination that cannot be a backup.** Inside (or
   containing) the data or objects directory, missing, or not writable:
   each is refused by name before anything is written. A destination that
   does not exist is NOT created, because the classic way this fails is an
   unmounted disk: the mount point is an empty directory on the root disk,
   and a backup that "succeeds" into it never left the box.
2. **Writes a snapshot directory**, `dbbasic-snapshot-<UTC timestamp>/`,
   holding `objects/`, `data/...` and `manifest.json`, staged under a
   `.partial-` name and renamed only when complete, so a crash leaves
   something that is visibly not a backup (and is swept next run).
3. **Hard-links unchanged files to the previous snapshot** (rsync's
   --link-dest, with stdlib os.link). See "Why a directory of hard links".
4. **Prunes its own old snapshots** to DBBASIC_BACKUP_KEEP.
5. **Restore-tests the snapshot it just wrote** into a throwaway temp
   directory (see `restore_test`), and records the outcome.
6. **Optionally runs DBBASIC_BACKUP_AFTER_COMMAND** with the snapshot
   path, the hook for encryption or shipping (see "Encryption").

Status (last backup, last restore test, problems) is a small JSON file in
the data directory, `.backup_status.json`, read by /admin/status, the
system dashboard's attention provider and the daemon's log line.

**Why a directory of hard links and not a tar.gz.** The existing archive
format (object_backup) re-reads and re-compresses every byte on every run,
so a box with 40GB of uploaded files writes 40GB to the destination each
night and keeping a week of them costs 280GB. A snapshot directory lets an
unchanged file be a hard link to the same file in the previous snapshot:
each run writes only what changed, every snapshot is still a complete,
plain tree a person can `cp -a` back, and deleting an old snapshot frees
only what no newer one shares. It is the rsync --link-dest / Time Machine
design, it needs nothing outside the standard library, and it works on
any POSIX filesystem including NFS. Where links are not supported (some
SMB mounts, a FAT disk) os.link fails and the file is simply copied: the
run is slower and bigger, never wrong.

"Unchanged" is decided by the LIVE file's (inode, size, mtime_ns) matching
what the previous manifest recorded, the way rsync's quick check does.
The server writes collections by atomic rename (a new inode) or by
append (a new size), so either kind of write defeats the match. Links are
taken only from a previous snapshot whose own restore test PASSED: a file
that rotted at the destination would otherwise be linked forward forever,
so a failed restore test makes the next run a full copy.

**Consistency.** A collection's records.tsv and its change log
(record_changes/<name>/changes.jsonl) are captured as a pair under that
collection's own write lock (object_records._records_file_lock, the lock
every record writer holds while it writes both), so the table and its
audit trail in a snapshot agree to the row. The lock is held only to open
the two files and note their sizes; the copy then reads that many bytes
from the open descriptors after the lock is released. That is exact for
both storage modes: a classic rewrite renames a new file into place and
the open descriptor keeps the old one; an append only adds bytes past the
noted size. Every other file is copied from an open descriptor up to the
size it had when opened, which is the same "whole old version or whole new
version" the server's atomic writes already give any reader.

What this does NOT give is one instant across the whole box: collection A
is captured before collection B, so a write to both in between appears in
B only. There is no global write barrier in this server to take, and
inventing one for backups would stall every writer for the length of a
copy. User file bytes are copied after the `files` records, so a file
deleted mid-run can leave a record whose bytes are missing; the restore
test names any such record as a warning (the same check object_backup's
verify makes), rather than pretending the snapshot is perfect.

**Secrets.** Exactly what object_backup includes, no more: the same
RUNTIME_DATA_DIRS and RUNTIME_DATA_FILES, the same skip rules. Identity
contributes users.tsv and accounts.tsv only; password hashes, sessions,
API keys and third-party service keys stay on the box, as do the exchange
private keys and environment files. A restored box knows its users, but
nobody can sign in until credentials are re-issued. That is deliberate: a
destination is by definition somewhere else -- a NAS, a synced folder --
and the less it holds the less a stolen backup is worth.

**Encryption.** The standard library has no AES, and this module does not
invent cryptography. The destination should be an encrypted disk, or the
tool that syncs it away should encrypt (restic, borg, rclone crypt).
DBBASIC_BACKUP_AFTER_COMMAND is the clean hook for that: it runs (no
shell, argv split with shlex) with the finished snapshot's path appended,
only after the restore test passes, and a failure is recorded as a problem
like any other.

**Bounded.** Snapshots are bounded by DBBASIC_BACKUP_KEEP; the status
file keeps the last HISTORY_LIMIT events; a restore test's temp directory
is removed whether it passes or fails.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

import object_backup
import object_data_dir_fs

DESTINATION_ENV = "DBBASIC_BACKUP_DESTINATION"
INTERVAL_ENV = "DBBASIC_BACKUP_INTERVAL_SECONDS"
KEEP_ENV = "DBBASIC_BACKUP_KEEP"
RESTORE_TEST_DIR_ENV = "DBBASIC_BACKUP_RESTORE_TEST_DIR"
AFTER_COMMAND_ENV = "DBBASIC_BACKUP_AFTER_COMMAND"

DEFAULT_INTERVAL_SECONDS = 86400
MIN_INTERVAL_SECONDS = 60
DEFAULT_KEEP = 7
MIN_KEEP = 2
# A failed run is retried sooner than a full interval, but not on every
# daemon tick: a destination that is down should not be hammered.
RETRY_AFTER_FAILURE_SECONDS = 3600
AFTER_COMMAND_TIMEOUT_SECONDS = 3600
FINGERPRINT_TIMEOUT_SECONDS = 3600
HISTORY_LIMIT = 30

FORMAT_VERSION = 1
SNAPSHOT_TYPE = "dbbasic-snapshot"
SNAPSHOT_PREFIX = "dbbasic-snapshot-"
PARTIAL_PREFIX = ".partial-"
MANIFEST_NAME = "manifest.json"
RESTORE_TEST_NAME = "restore-test.json"
LOCK_NAME = ".dbbasic-backup.lock"
STATUS_NAME = ".backup_status.json"
SNAPSHOT_RE = re.compile(r"^dbbasic-snapshot-\d{8}T\d{12}Z$")
PARTIAL_RE = re.compile(r"^\.partial-dbbasic-snapshot-\d{8}T\d{12}Z$")
_COPY_CHUNK = 1024 * 1024

_STATUS_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()


class BackupScheduleError(Exception):
    """A backup or restore test was refused or could not complete."""


# --- settings -----------------------------------------------------------------------


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int) -> int:
    raw = str(env.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def config(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The scheduled-backup settings, read from the environment."""
    env = os.environ if env is None else env
    destination = str(env.get(DESTINATION_ENV, "") or "").strip()
    return {
        "enabled": bool(destination),
        "destination": destination or None,
        "interval_seconds": _env_int(env, INTERVAL_ENV, DEFAULT_INTERVAL_SECONDS,
                                     MIN_INTERVAL_SECONDS),
        "keep": _env_int(env, KEEP_ENV, DEFAULT_KEEP, MIN_KEEP),
        "restore_test_dir": str(env.get(RESTORE_TEST_DIR_ENV, "") or "").strip() or None,
        "after_command": str(env.get(AFTER_COMMAND_ENV, "") or "").strip() or None,
        "env": {
            "destination": DESTINATION_ENV,
            "interval_seconds": INTERVAL_ENV,
            "keep": KEEP_ENV,
            "restore_test_dir": RESTORE_TEST_DIR_ENV,
            "after_command": AFTER_COMMAND_ENV,
        },
    }


def _overlaps(a: Path, b: Path) -> bool:
    a, b = a.resolve(strict=False), b.resolve(strict=False)
    return a == b or a.is_relative_to(b) or b.is_relative_to(a)


def destination_problems(destination: Path | str, *, data_dir: Path | str,
                         objects_dir: Path | str | None = None,
                         probe_write: bool = True) -> list[str]:
    """Why this destination must be refused; empty when it may be used.

    `probe_write` creates and removes a file to prove the destination is
    writable (a run does this); status reads pass False and ask os.access,
    so a dashboard polling every ten seconds does not write to a NAS.
    """
    dest = Path(destination)
    problems: list[str] = []
    if not dest.is_absolute():
        problems.append(f"{DESTINATION_ENV} must be an absolute path")
    for label, root in (("data directory", data_dir), ("objects directory", objects_dir)):
        if root is not None and _overlaps(dest, Path(root)):
            problems.append(
                f"the backup destination overlaps the {label}; a backup must live "
                "somewhere the box's own data does not")
    if problems:
        return problems
    if not dest.is_dir():
        return [f"the backup destination does not exist or is not a directory "
                f"(is the disk mounted?); it is never created automatically"]
    if not probe_write:
        if not os.access(dest, os.W_OK | os.X_OK):
            problems.append("the backup destination is not writable")
        return problems
    try:
        handle, probe = tempfile.mkstemp(prefix=".dbbasic-write-check-", dir=dest)
        os.close(handle)
        os.unlink(probe)
    except OSError as exc:
        problems.append(f"the backup destination is not writable: {exc.strerror or exc}")
    return problems


def destination_warnings(destination: Path | str, *, data_dir: Path | str) -> list[str]:
    try:
        same = os.stat(destination).st_dev == os.stat(data_dir).st_dev
    except OSError:
        return []
    if same:
        return ["the backup destination is on the same filesystem as the data directory: "
                "it does not leave the box unless something syncs it away"]
    return []


# --- snapshots on the destination ---------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _parse_iso(value: Any) -> datetime | None:
    text = str(value or "").strip().replace("Z", "+00:00")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def list_snapshots(destination: Path | str) -> list[Path]:
    """This module's completed snapshots at the destination, newest first.

    Only directories named like ours AND holding a manifest that says it
    is ours: retention deletes from this list, so anything else that lives
    at the destination -- another tool's files, a hand-made copy -- is
    invisible to it.
    """
    dest = Path(destination)
    if not dest.is_dir():
        return []
    found = []
    for entry in dest.iterdir():
        if not SNAPSHOT_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_dir():
            continue
        manifest = _read_json(entry / MANIFEST_NAME)
        if isinstance(manifest, dict) and manifest.get("type") == SNAPSHOT_TYPE:
            found.append(entry)
    return sorted(found, key=lambda path: path.name, reverse=True)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write_json_atomic(path: Path, payload: Any, *, fsync: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        if fsync:
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(temp, path)


def _restore_test_passed(snapshot: Path) -> bool:
    result = _read_json(snapshot / RESTORE_TEST_NAME)
    return isinstance(result, dict) and result.get("ok") is True


@contextmanager
def _destination_lock(destination: Path) -> Iterator[None]:
    """One run per destination at a time, across processes (the daemon and
    an HTTP-triggered run in a server worker may both try)."""
    try:
        import fcntl
    except ImportError:  # no flock: the in-process lock is all there is
        fcntl = None
    if not _RUN_LOCK.acquire(blocking=False):
        raise BackupScheduleError("another backup or restore test is already running")
    try:
        with (destination / LOCK_NAME).open("a") as handle:
            if fcntl is not None:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise BackupScheduleError(
                        "another backup or restore test is already running "
                        "against this destination") from exc
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        _RUN_LOCK.release()


# --- capture ------------------------------------------------------------------------


def _copy_fd(source_fd: int, size: int, target: Path) -> str:
    """Copy exactly `size` bytes from an open descriptor; return sha256."""
    digest = hashlib.sha256()
    remaining = size
    target.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    out_fd = os.open(target, flags, 0o600)
    try:
        offset = 0
        while remaining > 0:
            chunk = os.pread(source_fd, min(_COPY_CHUNK, remaining), offset)
            if not chunk:
                raise BackupScheduleError(f"file shrank while being copied: {target.name}")
            os.write(out_fd, chunk)
            digest.update(chunk)
            offset += len(chunk)
            remaining -= len(chunk)
    finally:
        os.close(out_fd)
    return digest.hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_COPY_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


class _Capture:
    """Writes one snapshot's files into a staging directory."""

    def __init__(self, staging: Path, previous: Path | None, previous_manifest: dict | None):
        self.staging = staging
        self.previous = previous
        self.previous_files = (previous_manifest or {}).get("files") or {}
        self.files: dict[str, dict[str, Any]] = {}
        self.dirs: set[str] = set()
        self.copied = self.linked = 0
        self.copied_bytes = 0

    def add_dir(self, rel: str) -> None:
        self.dirs.add(rel)

    def add_open(self, rel: str, fd: int, size: int, stat_result: os.stat_result) -> None:
        """Capture `size` bytes of an already-open file as `rel`."""
        if rel in self.files:
            return
        target = self.staging / rel
        signature = [int(stat_result.st_ino), int(size), int(stat_result.st_mtime_ns)]
        mode = stat_result.st_mode & 0o777
        prior = self.previous_files.get(rel)
        if (self.previous is not None and isinstance(prior, dict)
                and prior.get("src") == signature and prior.get("size") == size):
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.link(self.previous / rel, target)
            except OSError:
                pass  # links unsupported or the old file is gone: copy instead
            else:
                self.files[rel] = {"sha256": prior["sha256"], "size": size,
                                   "mode": mode, "src": signature}
                self.linked += 1
                return
        sha = _copy_fd(fd, size, target)
        self.files[rel] = {"sha256": sha, "size": size, "mode": mode, "src": signature}
        self.copied += 1
        self.copied_bytes += size

    def add_path(self, rel: str, path: Path) -> None:
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        except FileNotFoundError:
            return  # removed between listing and copying: it was not there
        try:
            stat_result = os.fstat(fd)
            self.add_open(rel, fd, stat_result.st_size, stat_result)
        finally:
            os.close(fd)


def _walk(source_root: Path, rel_root: str) -> Iterator[tuple[str, Path, bool]]:
    """(relpath, path, is_dir) under source_root, with object_backup's
    exact skip rules (caches, dotfiles, temp and lock files)."""
    if not source_root.is_dir():
        return
    yield rel_root, source_root, True
    for path in sorted(source_root.rglob("*"), key=lambda p: p.relative_to(source_root).as_posix()):
        if object_backup._should_skip(path, source_root):
            continue
        rel = f"{rel_root}/{path.relative_to(source_root).as_posix()}"
        if path.is_symlink():
            continue
        yield rel, path, path.is_dir()


def _collections_with_records(data_dir: Path) -> list[str]:
    root = data_dir / "collections"
    if not root.is_dir():
        return []
    return sorted(entry.name for entry in root.iterdir()
                  if entry.is_dir() and not entry.name.startswith(".")
                  and (entry / "records.tsv").is_file())


def _capture_collection_pair(capture: _Capture, data_dir: Path, collection: str) -> None:
    """records.tsv and its change log, opened together under the write lock."""
    import object_records

    records = data_dir / "collections" / collection / "records.tsv"
    changes = data_dir / "record_changes" / collection / "changes.jsonl"
    opened: list[tuple[str, int, os.stat_result]] = []
    try:
        with object_records._records_file_lock(records):
            for rel, path in ((f"data/collections/{collection}/records.tsv", records),
                              (f"data/record_changes/{collection}/changes.jsonl", changes)):
                try:
                    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
                except FileNotFoundError:
                    continue
                opened.append((rel, fd, os.fstat(fd)))
        for rel, fd, stat_result in opened:
            capture.add_open(rel, fd, stat_result.st_size, stat_result)
    finally:
        for _, fd, _ in opened:
            os.close(fd)


def _excluded_top_level(data_dir: Path) -> list[str]:
    if not data_dir.is_dir():
        return []
    included = set(object_backup.RUNTIME_DATA_DIRS)
    names = []
    for entry in sorted(data_dir.iterdir(), key=lambda p: p.name):
        if entry.name in included:
            continue
        if entry.name == "identity":
            kept = {Path(name).name for name in object_backup.RUNTIME_DATA_FILES}
            names.extend(f"identity/{child.name}" for child in sorted(entry.iterdir())
                         if child.name not in kept)
            continue
        names.append(entry.name)
    return names


def _objects_tree_sha(files: Mapping[str, Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        if rel == "objects" or rel.startswith("objects/"):
            digest.update(f"{rel}\0{files[rel]['sha256']}\n".encode("utf-8"))
    return digest.hexdigest()


def _snapshot_name(moment: datetime) -> str:
    return SNAPSHOT_PREFIX + moment.strftime("%Y%m%dT%H%M%S%fZ")


def create_snapshot(
    destination: Path | str,
    *,
    data_dir: Path | str,
    objects_dir: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Write one snapshot to the destination; return its summary.

    Raises BackupScheduleError for a refused destination. The caller holds
    the destination lock (run_backup does).
    """
    dest = Path(destination)
    data_path = Path(data_dir)
    objects_path = object_backup._objects_dir(objects_dir)
    problems = destination_problems(dest, data_dir=data_path, objects_dir=objects_path)
    if problems:
        raise BackupScheduleError("; ".join(problems))

    started = time.monotonic()
    moment = now or _utc_now()
    name = _snapshot_name(moment)
    final = dest / name
    if final.exists():
        raise BackupScheduleError(f"snapshot already exists: {name}")
    staging = dest / f"{PARTIAL_PREFIX}{name}"
    _sweep_partials(dest)

    snapshots = list_snapshots(dest)
    previous = snapshots[0] if snapshots else None
    previous_manifest = None
    if previous is not None and _restore_test_passed(previous):
        previous_manifest = _read_json(previous / MANIFEST_NAME)
    else:
        previous = None  # untested or failed: never link forward from it

    staging.mkdir(mode=0o700)
    capture = _Capture(staging, previous, previous_manifest)
    try:
        # 1. Each collection's table and change log, as a pair under its lock.
        collections = _collections_with_records(data_path)
        for collection in collections:
            _capture_collection_pair(capture, data_path, collection)
        # 2. Everything else, in object_backup's order: objects, then data
        #    roots (user_files after the files records, see the docstring).
        for source, rel_root in object_backup._runtime_sources(objects_path, data_path):
            rel_text = rel_root.as_posix()
            if rel_text.removeprefix("data/") in object_backup.RUNTIME_DATA_FILES:
                if source.is_file():
                    capture.add_path(rel_text, source)
                continue
            for rel, path, is_dir in _walk(source, rel_text):
                if is_dir:
                    capture.add_dir(rel)
                else:
                    capture.add_path(rel, path)
        fingerprint = fingerprint_tree(staging)
        manifest = {
            "type": SNAPSHOT_TYPE,
            "format_version": FORMAT_VERSION,
            "name": name,
            "created_at": _iso(moment),
            "files": capture.files,
            "dirs": sorted(capture.dirs),
            "file_count": len(capture.files),
            "bytes": sum(int(entry["size"]) for entry in capture.files.values()),
            "copied": capture.copied,
            "linked": capture.linked,
            "copied_bytes": capture.copied_bytes,
            "linked_from": previous.name if previous is not None else None,
            "objects_sha256": _objects_tree_sha(capture.files),
            "fingerprint": fingerprint,
            "included": {
                "objects": "the objects directory (object source)",
                "data_dirs": list(object_backup.RUNTIME_DATA_DIRS),
                "data_files": list(object_backup.RUNTIME_DATA_FILES),
            },
            "excluded": _excluded_top_level(data_path),
            "notes": [
                "identity: users.tsv and accounts.tsv only; password hashes, sessions, "
                "api keys and service keys are not included",
                "exchange private keys, environment files, caches, lock and temp "
                "files are not included",
                "each collection's records.tsv and change log were captured together "
                "under its write lock; collections were captured one after another, "
                "not at a single instant",
            ],
            "duration_seconds": round(time.monotonic() - started, 3),
        }
        _write_json_atomic(staging / MANIFEST_NAME, manifest, fsync=True)
        os.rename(staging, final)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return _summary(final, manifest)


def _summary(snapshot: Path, manifest: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": snapshot.name,
        "path": str(snapshot),
        "created_at": manifest.get("created_at"),
        "files": manifest.get("file_count"),
        "bytes": manifest.get("bytes"),
        "copied": manifest.get("copied"),
        "linked": manifest.get("linked"),
        "copied_bytes": manifest.get("copied_bytes"),
        "linked_from": manifest.get("linked_from"),
        "duration_seconds": manifest.get("duration_seconds"),
        "collections": len((manifest.get("fingerprint") or {}).get("collections") or {}),
    }


def _sweep_partials(dest: Path) -> list[str]:
    removed = []
    for entry in dest.iterdir():
        if PARTIAL_RE.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
            removed.append(entry.name)
    return removed


def prune_snapshots(destination: Path | str, keep: int) -> list[str]:
    """Delete this module's oldest snapshots beyond `keep`.

    Never touches anything list_snapshots does not recognise as its own,
    never goes below MIN_KEEP, and never removes the newest snapshot whose
    restore test passed -- if every recent run produced a snapshot that
    fails its test, the last known-good one is the backup that matters.
    """
    keep = max(MIN_KEEP, int(keep))
    snapshots = list_snapshots(destination)
    protected = next((snap for snap in snapshots if _restore_test_passed(snap)), None)
    removed = []
    for snapshot in snapshots[keep:]:
        if snapshot == protected:
            continue
        shutil.rmtree(snapshot)
        removed.append(snapshot.name)
    return removed


# --- restore ------------------------------------------------------------------------


def _load_manifest(snapshot: Path) -> dict[str, Any]:
    manifest = _read_json(snapshot / MANIFEST_NAME)
    if not isinstance(manifest, dict) or manifest.get("type") != SNAPSHOT_TYPE:
        raise BackupScheduleError(f"{snapshot.name} has no readable {MANIFEST_NAME}")
    if manifest.get("format_version") != FORMAT_VERSION:
        raise BackupScheduleError(
            f"unsupported snapshot format version: {manifest.get('format_version')}")
    if not isinstance(manifest.get("files"), dict):
        raise BackupScheduleError("snapshot manifest has no file list")
    return manifest


def _safe_rel(rel: str) -> tuple[str, ...]:
    parts = tuple(rel.split("/"))
    if not parts or parts[0] not in ("objects", "data") or any(
            part in ("", ".", "..") for part in parts) or rel.startswith("/"):
        raise BackupScheduleError(f"unsafe path in snapshot manifest: {rel!r}")
    return parts


def _target(parts: tuple[str, ...], objects_dir: Path, data_dir: Path) -> Path:
    root = objects_dir if parts[0] == "objects" else data_dir
    return root.joinpath(*parts[1:])


def restore_snapshot(
    snapshot: Path | str,
    *,
    objects_dir: Path | str,
    data_dir: Path | str,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Copy a snapshot back into object and data directories.

    The same function the restore test uses, so what the test proves is
    what an operator runs. Every byte is hashed as it is copied and
    compared with the manifest; the first mismatch stops the restore.
    Refuses to replace an existing file unless `overwrite` (stop the
    server first; see docs/scheduled-backups.md).
    """
    snap = Path(snapshot)
    manifest = _load_manifest(snap)
    objects_path, data_path = Path(objects_dir), Path(data_dir)
    planned = []
    for rel in sorted(manifest["files"]):
        parts = _safe_rel(rel)
        target = _target(parts, objects_path, data_path)
        if target.exists() and not overwrite:
            raise BackupScheduleError(f"restore target already exists: {target}")
        planned.append((rel, target))
    for rel in manifest.get("dirs") or []:
        _target(_safe_rel(rel), objects_path, data_path).mkdir(parents=True, exist_ok=True)
    restored_bytes = 0
    for rel, target in planned:
        entry = manifest["files"][rel]
        source = snap / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f".{target.name}.restore.tmp")
        digest = hashlib.sha256()
        try:
            with source.open("rb") as src, temp.open("wb") as out:
                for chunk in iter(lambda: src.read(_COPY_CHUNK), b""):
                    digest.update(chunk)
                    out.write(chunk)
        except FileNotFoundError as exc:
            temp.unlink(missing_ok=True)
            raise BackupScheduleError(f"missing from snapshot: {rel}") from exc
        if digest.hexdigest() != entry.get("sha256"):
            temp.unlink(missing_ok=True)
            raise BackupScheduleError(f"content does not match the manifest: {rel}")
        os.chmod(temp, int(entry.get("mode") or 0o600) & 0o777 or 0o600)
        os.replace(temp, target)
        restored_bytes += int(entry.get("size") or 0)
    return {"snapshot": snap.name, "files": len(planned), "bytes": restored_bytes,
            "objects_dir": str(objects_path), "data_dir": str(data_path)}


# --- fingerprint: what the server's own loaders make of a tree ----------------------


def _fingerprint_here(data_dir: Path) -> dict[str, Any]:
    """Load a tree with the server's loaders. Runs in a child process whose
    DBBASIC_DATA_DIR / DBBASIC_OBJECTS_DIR point at the tree (see
    fingerprint_tree), so no default path can reach live data."""
    import object_identity
    import object_permission_store
    import object_records
    import object_schemas

    result: dict[str, Any] = {"collections": {}, "schemas": {}}
    for collection in _collections_with_records(data_dir):
        try:
            rows = object_records.read_collection_records(collection, base_dir=data_dir)
        except Exception as exc:  # noqa: BLE001 -- reported, not raised
            result["collections"][collection] = {"error": f"{type(exc).__name__}: {exc}"}
            continue
        rows = sorted(rows, key=lambda row: str(row.get("id", "")))
        payload = json.dumps(rows, sort_keys=True, ensure_ascii=False,
                             separators=(",", ":"), default=str)
        result["collections"][collection] = {
            "count": len(rows),
            "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        }
    schema_root = data_dir / "schemas"
    if schema_root.is_dir():
        for path in sorted(schema_root.glob("*.json")):
            if path.name.startswith("."):
                continue
            try:
                schema = object_schemas.get_schema(path.stem, base_dir=data_dir)
                fields = schema.get("fields") or []
                result["schemas"][path.stem] = {"fields": len(fields)}
            except Exception as exc:  # noqa: BLE001
                result["schemas"][path.stem] = {"error": f"{type(exc).__name__}: {exc}"}
    policy_file = object_permission_store.policy_path(data_dir)
    if policy_file.is_file():
        try:
            json.loads(policy_file.read_text(encoding="utf-8"))
            policy = object_permission_store.load_policy(data_dir)
            result["permissions"] = {"rules": len(policy.rules)}
        except Exception as exc:  # noqa: BLE001
            result["permissions"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        result["identity"] = {
            "users": len(object_identity.list_users(base_dir=data_dir)),
            "accounts": len(object_identity.list_accounts(base_dir=data_dir)),
        }
    except Exception as exc:  # noqa: BLE001
        result["identity"] = {"error": f"{type(exc).__name__}: {exc}"}
    return result


def fingerprint_tree(root: Path | str) -> dict[str, Any]:
    """Run the server's loaders over `root`/data in a fresh child process.

    A child process because (a) its environment points every default path
    at the tree being checked, so even code that falls back to
    DBBASIC_DATA_DIR reads the copy and never the live box; (b) the
    loaders cache what they read, and those caches belong to a process
    that is about to exit, not to the daemon; and (c) it is how the box
    would actually boot after a restore: a new process reading these
    directories cold.
    """
    tree = Path(root)
    env = dict(os.environ)
    env["DBBASIC_DATA_DIR"] = str(tree / "data")
    env["DBBASIC_OBJECTS_DIR"] = str(tree / "objects")
    env.pop("DBBASIC_OVERRIDES_DIR", None)
    here = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = here + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "object_backup_schedule", "_fingerprint", str(tree / "data")],
            cwd=str(tree), env=env, capture_output=True, text=True,
            timeout=FINGERPRINT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupScheduleError(f"could not load the tree with the server's loaders: {exc}") from exc
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip().splitlines()[-3:]
        raise BackupScheduleError(
            "the server's loaders could not read the tree: " + " | ".join(tail))
    try:
        return json.loads(completed.stdout)
    except ValueError as exc:
        raise BackupScheduleError("the loader process returned unreadable output") from exc


# --- the restore test ---------------------------------------------------------------


def _compare_fingerprints(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> list[str]:
    errors = []
    want = expected.get("collections") or {}
    got = actual.get("collections") or {}
    for name in sorted(set(want) | set(got)):
        if name not in got:
            errors.append(f"collection {name}: in the snapshot's manifest but did not load")
            continue
        if name not in want:
            errors.append(f"collection {name}: loaded but is not in the manifest")
            continue
        if "error" in got[name]:
            errors.append(f"collection {name}: does not load: {got[name]['error']}")
        elif got[name] != want[name]:
            errors.append(
                f"collection {name}: {got[name].get('count')} record(s) with content hash "
                f"{str(got[name].get('sha256'))[:12]}, expected {want[name].get('count')} "
                f"with {str(want[name].get('sha256'))[:12]}")
    want_schemas = expected.get("schemas") or {}
    got_schemas = actual.get("schemas") or {}
    for name in sorted(set(want_schemas) | set(got_schemas)):
        entry = got_schemas.get(name)
        if entry is None:
            errors.append(f"schema {name}: in the manifest but not restored")
        elif "error" in entry:
            errors.append(f"schema {name}: does not load: {entry['error']}")
        elif entry != want_schemas.get(name):
            errors.append(f"schema {name}: restored {entry}, expected {want_schemas.get(name)}")
    for key in ("permissions", "identity"):
        if expected.get(key) != actual.get(key):
            errors.append(f"{key}: restored {actual.get(key)}, expected {expected.get(key)}")
    return errors


def _missing_file_bytes(data_dir: Path) -> list[str]:
    records = data_dir / "collections" / "files" / "records.tsv"
    if not records.is_file():
        return []
    import object_backup_index

    try:
        rows = object_backup_index._parse_tsv_by_id(records.read_bytes())
    except Exception:  # noqa: BLE001 -- its own load check reports an unparseable table
        return []
    return [f"files/{record_id} (owner {row.get('owner_id') or ''})"
            for record_id, row in sorted(rows.items())
            if not (data_dir / "user_files" / str(row.get("owner_id") or "") / record_id).is_file()]


def restore_test(
    snapshot: Path | str,
    *,
    work_dir: Path | str | None = None,
    live_dirs: tuple[Path | str | None, ...] = (),
) -> dict[str, Any]:
    """Restore a snapshot into a throwaway directory and check it.

    Checks, in order, and reports every failure rather than the first:
    1. the manifest reads and is this format;
    2. the snapshot holds exactly the manifest's files -- none missing,
       none of a different size, nothing extra under objects/ or data/;
    3. restore_snapshot (the operator's restore) copies every file into a
       fresh temp directory, hashing every byte against the manifest;
    4. the restored objects tree hashes to the manifest's objects_sha256;
    5. the server's own loaders, in a fresh process pointed at the temp
       directory, load every collection to the same record count and
       content hash recorded when the snapshot was taken, every schema
       loads, the permission policy loads with the same number of rules,
       and the users and accounts registries read the same counts.
    `files` records whose bytes are absent are warnings, not failures.

    Never touches live data: the temp directory is refused if it overlaps
    any of `live_dirs`, and it is removed afterwards whatever happened.
    """
    snap = Path(snapshot)
    started_at = _utc_now()
    started = time.monotonic()
    errors: list[str] = []
    warnings: list[str] = []
    checked: dict[str, Any] = {}
    base = Path(work_dir) if work_dir else Path(tempfile.gettempdir())
    for live in live_dirs:
        # One direction only: the scratch directory is a fresh mkdtemp
        # under `base`, so live data under `base` (the system temp dir
        # holding a test box, say) is never reached; `base` under live
        # data would put the restore inside it.
        if live is not None and base.resolve(strict=False).is_relative_to(
                Path(live).resolve(strict=False)):
            raise BackupScheduleError(
                "the restore test directory overlaps live data; set "
                f"{RESTORE_TEST_DIR_ENV} somewhere else")
    try:
        manifest = _load_manifest(snap)
    except BackupScheduleError as exc:
        errors.append(str(exc))
        manifest = None

    if manifest is not None:
        files = manifest["files"]
        for rel, entry in sorted(files.items()):
            try:
                _safe_rel(rel)
            except BackupScheduleError as exc:
                errors.append(str(exc))
                continue
            path = snap / rel
            if not path.is_file():
                errors.append(f"missing from snapshot: {rel}")
            elif path.stat().st_size != int(entry.get("size", -1)):
                errors.append(f"size differs from the manifest: {rel}")
        for top in ("objects", "data"):
            # _walk skips what a capture skips (dotfiles, temp and lock
            # files): a loader's derived sidecar is not a stowaway.
            for rel, path, is_dir in _walk(snap / top, top):
                if not is_dir and rel not in files:
                    errors.append(f"not in the manifest: {rel}")

        scratch = Path(tempfile.mkdtemp(prefix="dbbasic-restore-test-", dir=base))
        try:
            if not errors:
                try:
                    restored = restore_snapshot(snap, objects_dir=scratch / "objects",
                                                data_dir=scratch / "data")
                    checked["files"] = restored["files"]
                    checked["bytes"] = restored["bytes"]
                except BackupScheduleError as exc:
                    errors.append(str(exc))
            if not errors:
                restored_files = {}
                for rel, path, is_dir in _walk_all(scratch / "objects", "objects"):
                    if not is_dir:
                        restored_files[rel] = {"sha256": _sha256_file(path)}
                objects_sha = _objects_tree_sha(restored_files)
                checked["objects"] = len(restored_files)
                if objects_sha != manifest.get("objects_sha256"):
                    errors.append("objects: the restored source tree does not hash to the manifest's")
                try:
                    actual = fingerprint_tree(scratch)
                except BackupScheduleError as exc:
                    errors.append(str(exc))
                else:
                    errors.extend(_compare_fingerprints(manifest.get("fingerprint") or {}, actual))
                    checked["collections"] = len(actual.get("collections") or {})
                    checked["records"] = sum(int(entry.get("count") or 0) for entry in
                                             (actual.get("collections") or {}).values())
                    checked["schemas"] = len(actual.get("schemas") or {})
                warnings.extend(
                    f"file record {name} has no bytes in this snapshot"
                    for name in _missing_file_bytes(scratch / "data"))
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    result = {
        "ok": not errors,
        "snapshot": snap.name,
        "tested_at": _iso(started_at),
        "duration_seconds": round(time.monotonic() - started, 3),
        "errors": errors[:50],
        "error_count": len(errors),
        "warnings": warnings[:50],
        "checked": checked,
    }
    try:
        if snap.is_dir():
            _write_json_atomic(snap / RESTORE_TEST_NAME, result)
    except OSError:
        pass  # the status file still records it
    return result


def _walk_all(root: Path, rel_root: str) -> Iterator[tuple[str, Path, bool]]:
    if not root.is_dir():
        return
    for path in sorted(root.rglob("*")):
        rel = f"{rel_root}/{path.relative_to(root).as_posix()}"
        yield rel, path, path.is_dir() and not path.is_symlink()


# --- status -------------------------------------------------------------------------


def status_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / STATUS_NAME


def read_status(data_dir: Path | str) -> dict[str, Any]:
    payload = _read_json(status_path(data_dir))
    return payload if isinstance(payload, dict) else {}


def _record(data_dir: Path | str, **updates: Any) -> dict[str, Any]:
    with _STATUS_LOCK:
        current = read_status(data_dir)
        event = updates.pop("event", None)
        current.update(updates)
        if event is not None:
            history = list(current.get("history") or [])
            history.append(event)
            current["history"] = history[-HISTORY_LIMIT:]
        _write_json_atomic(status_path(data_dir), current)
        return current


def _age_seconds(value: Any, now: datetime) -> float | None:
    moment = _parse_iso(value)
    return None if moment is None else max(0.0, (now - moment).total_seconds())


def _live_run(running: Any) -> dict[str, Any] | None:
    """The recorded in-progress run, or None if the process that started it
    is gone. A daemon killed mid-backup cannot clear its own marker, and a
    page saying "running since Tuesday" would be a lie that looks calm."""
    if not isinstance(running, dict):
        return None
    try:
        pid = int(running.get("pid"))
    except (TypeError, ValueError):
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return None
    except (PermissionError, OSError):
        pass  # exists but belongs to another user, or cannot be asked: keep it
    return running


def stale_after_seconds(interval_seconds: int) -> int:
    """How old the last good backup (or restore test) may be before it is a
    problem: two intervals plus an hour, so one slow or skipped run is not
    an alarm and two are."""
    return 2 * int(interval_seconds) + 3600


def status(data_dir: Path | str, *, env: Mapping[str, str] | None = None,
           objects_dir: Path | str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Everything an admin needs to know, with `problems` the loud part.

    `healthy` is True only when backups are configured AND nothing is
    wrong. A box with backups off is not healthy, it is unprotected; it
    says so in `note` and raises no alarm, because turning this on is the
    operator's decision and an alarm on every fresh install would teach
    everyone to ignore the band it sits in.
    """
    settings = config(env)
    now = now or _utc_now()
    state = read_status(data_dir)
    problems: list[dict[str, str]] = []
    warnings: list[str] = []
    payload: dict[str, Any] = {
        "enabled": settings["enabled"],
        "destination": settings["destination"],
        "interval_seconds": settings["interval_seconds"],
        "keep": settings["keep"],
        "after_command": bool(settings["after_command"]),
        "env": settings["env"],
        "running": _live_run(state.get("running")),
        "last_backup": state.get("last_backup"),
        "last_good_backup": state.get("last_good_backup"),
        "last_restore_test": state.get("last_restore_test"),
        "last_good_restore_test": state.get("last_good_restore_test"),
        "last_after_command": state.get("last_after_command"),
    }
    if not settings["enabled"]:
        payload.update(healthy=False, problems=[], warnings=[],
                       note=f"scheduled backups are off; set {DESTINATION_ENV} to turn them on")
        return payload

    for message in destination_problems(
            settings["destination"], data_dir=data_dir,
            objects_dir=object_backup._objects_dir(objects_dir), probe_write=False):
        problems.append({"id": "destination_refused", "message": message})
    if not problems:
        warnings.extend(destination_warnings(settings["destination"], data_dir=data_dir))

    stale_after = stale_after_seconds(settings["interval_seconds"])
    last = state.get("last_backup") or {}
    good = state.get("last_good_backup") or {}
    if last and last.get("ok") is False:
        problems.append({"id": "backup_failed",
                         "message": f"the last backup failed: {last.get('error')}"})
    good_age = _age_seconds(good.get("finished_at"), now)
    payload["last_good_backup_age_seconds"] = good_age
    if good_age is None:
        problems.append({"id": "backup_missing", "message": "no backup has completed yet"})
    elif good_age > stale_after:
        problems.append({"id": "backup_stale",
                         "message": f"the last good backup is {int(good_age // 3600)}h old"})

    test = state.get("last_restore_test") or {}
    good_test = state.get("last_good_restore_test") or {}
    if test and test.get("ok") is False:
        first = (test.get("errors") or ["unknown error"])[0]
        problems.append({"id": "restore_test_failed",
                         "message": f"the last restore test of {test.get('snapshot')} failed: {first}"})
    test_age = _age_seconds(good_test.get("tested_at"), now)
    payload["last_good_restore_test_age_seconds"] = test_age
    if test_age is None:
        problems.append({"id": "restore_test_missing",
                         "message": "no backup has passed a restore test yet"})
    elif test_age > stale_after:
        problems.append({"id": "restore_test_stale",
                         "message": f"the last passing restore test is {int(test_age // 3600)}h old"})

    after = state.get("last_after_command") or {}
    if settings["after_command"] and after.get("ok") is False:
        problems.append({"id": "after_command_failed",
                         "message": f"{AFTER_COMMAND_ENV} failed: {after.get('error')}"})

    payload.update(healthy=not problems, problems=problems, warnings=warnings)
    return payload


def summary_line(payload: Mapping[str, Any]) -> str:
    """One line for logs and banners."""
    if not payload.get("enabled"):
        return f"off (set {DESTINATION_ENV})"
    good = payload.get("last_good_backup") or {}
    test = payload.get("last_restore_test") or {}
    parts = [f"every {payload.get('interval_seconds')}s, keep {payload.get('keep')}"]
    if good:
        parts.append(f"last good {good.get('name')} ({_mb(good.get('bytes'))}, "
                     f"{good.get('duration_seconds')}s)")
    if test:
        parts.append(f"restore test {'ok' if test.get('ok') else 'FAILED'} "
                     f"({test.get('snapshot')})")
    if payload.get("problems"):
        parts.append("PROBLEMS: " + "; ".join(p["message"] for p in payload["problems"]))
    return " | ".join(parts)


def _mb(value: Any) -> str:
    try:
        return f"{int(value) / (1024 * 1024):.1f}MB"
    except (TypeError, ValueError):
        return "?"


# --- runs ---------------------------------------------------------------------------


def _run_after_command(command: str, snapshot: Path) -> dict[str, Any]:
    started = _utc_now()
    try:
        completed = subprocess.run(
            [*shlex.split(command), str(snapshot)], capture_output=True, text=True,
            timeout=AFTER_COMMAND_TIMEOUT_SECONDS, check=False)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "at": _iso(started), "snapshot": snapshot.name,
                "error": f"{type(exc).__name__}: {exc}"[:500]}
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout or "").strip()[-400:]
        return {"ok": False, "at": _iso(started), "snapshot": snapshot.name,
                "error": f"exit {completed.returncode}: {tail}"}
    return {"ok": True, "at": _iso(started), "snapshot": snapshot.name}


def run_restore_test(
    data_dir: Path | str,
    *,
    snapshot: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    objects_dir: Path | str | None = None,
    _locked: bool = False,
) -> dict[str, Any]:
    """Restore-test a snapshot (the newest by default) and record the result."""
    settings = config(env)
    if snapshot is None:
        if not settings["enabled"]:
            raise BackupScheduleError(f"scheduled backups are off; set {DESTINATION_ENV}")
        snapshots = list_snapshots(settings["destination"])
        if not snapshots:
            raise BackupScheduleError("there is no snapshot at the destination to test")
        snapshot = snapshots[0]
    live = (data_dir, object_backup._objects_dir(objects_dir))

    def _test() -> dict[str, Any]:
        try:
            return restore_test(snapshot, work_dir=settings["restore_test_dir"], live_dirs=live)
        except BackupScheduleError as exc:
            return {"ok": False, "snapshot": Path(snapshot).name, "tested_at": _iso(_utc_now()),
                    "errors": [str(exc)], "error_count": 1, "warnings": [], "checked": {}}

    if _locked or not settings["enabled"]:
        result = _test()
    else:
        with _destination_lock(Path(settings["destination"])):
            result = _test()
    updates: dict[str, Any] = {"last_restore_test": result,
                               "event": {"kind": "restore_test", "ok": result["ok"],
                                         "at": result["tested_at"],
                                         "snapshot": result["snapshot"]}}
    if result["ok"]:
        updates["last_good_restore_test"] = result
    _record(data_dir, **updates)
    return result


def run_backup(
    data_dir: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    objects_dir: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One full cycle: snapshot, prune, restore test, after-command, record.

    Never raises for a failed backup -- it records the failure (that is the
    point) and returns it. Raises BackupScheduleError only when backups are
    off or another run holds the destination.
    """
    settings = config(env)
    if not settings["enabled"]:
        raise BackupScheduleError(f"scheduled backups are off; set {DESTINATION_ENV}")
    dest = Path(settings["destination"])
    started_at = now or _utc_now()
    started = time.monotonic()
    result: dict[str, Any] = {"started_at": _iso(started_at)}

    refusals = destination_problems(dest, data_dir=data_dir,
                                    objects_dir=object_backup._objects_dir(objects_dir))
    if refusals:
        result.update(ok=False, error="; ".join(refusals), finished_at=_iso(_utc_now()))
        _record(data_dir, last_backup=result,
                event={"kind": "backup", "ok": False, "at": result["started_at"],
                       "error": result["error"]})
        return result

    with _destination_lock(dest):
        _record(data_dir, running={"kind": "backup", "started_at": result["started_at"],
                                   "pid": os.getpid()})
        try:
            previous = read_status(data_dir).get("last_good_backup") or {}
            summary = create_snapshot(dest, data_dir=data_dir, objects_dir=objects_dir,
                                      now=started_at)
            if previous.get("name") and not (dest / str(previous["name"])).is_dir() \
                    and previous.get("destination") == str(dest):
                summary.setdefault("warnings", []).append(
                    f"the previous snapshot {previous['name']} is no longer at the "
                    "destination (was the disk replaced or unmounted?); this run was a full copy")
            summary["destination"] = str(dest)
            summary.setdefault("warnings", []).extend(
                destination_warnings(dest, data_dir=data_dir))
            result.update(ok=True, **summary)
        except Exception as exc:  # noqa: BLE001 -- a failed backup is recorded, loudly
            result.update(ok=False, error=f"{type(exc).__name__}: {exc}"[:500])
        result["finished_at"] = _iso(_utc_now())
        result["total_seconds"] = round(time.monotonic() - started, 3)
        updates: dict[str, Any] = {
            "last_backup": result, "running": None,
            "event": {"kind": "backup", "ok": result["ok"], "at": result["started_at"],
                      "name": result.get("name"), "error": result.get("error")}}
        if result["ok"]:
            updates["last_good_backup"] = result
        _record(data_dir, **updates)
        if not result["ok"]:
            return result

        snapshot = dest / result["name"]
        _record(data_dir, running={"kind": "restore_test", "started_at": _iso(_utc_now()),
                                   "pid": os.getpid()})
        try:
            test = run_restore_test(data_dir, snapshot=snapshot, env=env,
                                    objects_dir=objects_dir, _locked=True)
        finally:
            _record(data_dir, running=None)
        result["restore_test"] = {"ok": test["ok"], "errors": test["errors"][:5]}
        try:
            result["pruned"] = prune_snapshots(dest, settings["keep"])
        except OSError as exc:
            result["prune_error"] = str(exc)
        if settings["after_command"]:
            if test["ok"]:
                after = _run_after_command(settings["after_command"], snapshot)
            else:
                after = {"ok": False, "at": _iso(_utc_now()), "snapshot": snapshot.name,
                         "error": "not run: the snapshot failed its restore test"}
            result["after_command"] = after
            _record(data_dir, last_after_command=after)
    return result


def due(data_dir: Path | str, *, env: Mapping[str, str] | None = None,
        now: datetime | None = None) -> bool:
    """Is a scheduled run due? On the interval after the last attempt, or
    RETRY_AFTER_FAILURE_SECONDS after a failed one if that is sooner."""
    settings = config(env)
    if not settings["enabled"]:
        return False
    now = now or _utc_now()
    last = read_status(data_dir).get("last_backup") or {}
    age = _age_seconds(last.get("started_at"), now)
    if age is None:
        return True
    wait = settings["interval_seconds"]
    if last.get("ok") is False:
        wait = min(wait, RETRY_AFTER_FAILURE_SECONDS)
    return age >= wait


_BACKGROUND: dict[str, threading.Thread] = {}


def start_in_background(kind: str, data_dir: Path | str, *,
                        objects_dir: Path | str | None = None,
                        on_done=None) -> threading.Thread | None:
    """Run a backup ("backup") or restore test ("restore_test") on a thread.

    Returns None when one is already running in this process. The daemon
    uses this so its poll loop (scheduler, queue, events) keeps turning
    while a large box is copied; the admin route uses it so a long backup
    is not an HTTP request a proxy will time out.
    """
    current = _BACKGROUND.get("run")
    if current is not None and current.is_alive():
        return None

    def _work() -> None:
        try:
            if kind == "backup":
                outcome = run_backup(data_dir, objects_dir=objects_dir)
            else:
                outcome = run_restore_test(data_dir, objects_dir=objects_dir)
        except BackupScheduleError as exc:
            outcome = {"ok": False, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 -- a thread must not die silently
            outcome = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                _record(data_dir, running=None)
            except OSError:
                pass
        if on_done is not None:
            on_done(kind, outcome)

    thread = threading.Thread(target=_work, name=f"dbbasic-{kind}", daemon=True)
    _BACKGROUND["run"] = thread
    thread.start()
    return thread


# --- CLI ----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scheduled backups to a destination outside the box, and restore tests.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("run", "back up now (then restore-test the result)"),
                       ("test", "restore-test a snapshot (the newest by default)"),
                       ("status", "show the backup status"),
                       ("list", "list snapshots at the destination")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--data-dir", type=Path)
        command.add_argument("--objects-dir", type=Path)
        if name == "test":
            command.add_argument("snapshot", nargs="?", type=Path)
    restore = sub.add_parser("restore", help="copy a snapshot into object and data directories")
    restore.add_argument("snapshot", type=Path)
    restore.add_argument("--objects-dir", type=Path, required=True)
    restore.add_argument("--data-dir", type=Path, required=True)
    restore.add_argument("--overwrite", action="store_true")
    fingerprint = sub.add_parser("_fingerprint")
    fingerprint.add_argument("data_dir", type=Path)
    args = parser.parse_args(argv)

    if args.command == "_fingerprint":
        print(json.dumps(_fingerprint_here(args.data_dir), sort_keys=True))
        return 0
    try:
        if args.command == "restore":
            refused = object_data_dir_fs.cli_guard(object_backup._data_dir(args.data_dir))
            if refused is not None:
                return refused
            output: Any = restore_snapshot(args.snapshot, objects_dir=args.objects_dir,
                                           data_dir=args.data_dir, overwrite=args.overwrite)
            code = 0
        else:
            data_dir = args.data_dir or object_backup._data_dir(None)
            if args.command == "run":
                output = run_backup(data_dir, objects_dir=args.objects_dir)
                code = 0 if output.get("ok") and (output.get("restore_test") or {}).get("ok") else 1
            elif args.command == "test":
                output = run_restore_test(data_dir, snapshot=args.snapshot,
                                          objects_dir=args.objects_dir)
                code = 0 if output["ok"] else 1
            elif args.command == "list":
                settings = config()
                output = [{"name": snap.name, "restore_test_ok": _restore_test_passed(snap)}
                          for snap in list_snapshots(settings["destination"] or ".")] \
                    if settings["enabled"] else []
                code = 0
            else:
                output = status(data_dir, objects_dir=args.objects_dir)
                code = 0 if output.get("healthy") or not output.get("enabled") else 1
    except BackupScheduleError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        return 1
    print(json.dumps(output, indent=2, sort_keys=True, default=str))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
