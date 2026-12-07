"""Runtime backup and restore helpers for DBBASIC Object Server.

The runtime backup format is intentionally narrow. It captures live object
source and runtime-owned data, but it does not include deployment secrets,
systemd units, provider metadata, virtualenvs, caches, or git history.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import tarfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, Sequence

import object_data_dir_fs
import object_replication_journal
from object_namespace import DEFAULT_OBJECTS_DIR, OBJECTS_DIR_ENV
from object_versions import DEFAULT_DATA_DIR

DATA_DIR_ENV = "DBBASIC_DATA_DIR"
BACKUPS_DIR_ENV = "DBBASIC_BACKUPS_DIR"
BACKUP_FORMAT_VERSION = 1
MANIFEST_NAME = "dbbasic-backup-manifest.json"
BACKUPS_DIR = "backups"
RUNTIME_DATA_DIRS = (
    "state",
    "logs",
    "versions",
    "source_changes",
    "schema_versions",
    "record_changes",
    "package_changes",
    "package_baselines",
    "reconciles",
    "file_changes",
    "files",
    "user_files",
    "permissions",
    "schemas",
    "collections",
)
# Individual files (not whole directories) that ride along. The identity
# directory also holds credentials.tsv (password hashes), sessions.tsv and
# api_keys.tsv (token hashes) and service_keys.tsv (third-party provider
# secrets); a backup archive is downloadable and is stored beside the data
# it protects, so those stay out and ONLY the registry of people is kept:
# who the users and accounts are, their status and roles. A restored box
# therefore knows its users but nobody can sign in until credentials are
# re-issued (a password reset / new keys) -- documented in
# docs/http-api-contract.md "Backups".
RUNTIME_DATA_FILES = (
    "identity/users.tsv",
    "identity/accounts.tsv",
)
# The runtime roots that are a record of what happened rather than the state
# it left: per-object source versions and change logs, per-schema versions,
# per-collection record change logs (and their gzip archives), the package
# change log, per-object file change logs and object logs. A package
# rollback keeps every one of them as it is on disk and records itself as a
# new entry (object_server._record_package_restore_history); only a full
# CLI restore (disaster recovery) writes them back from the archive.
HISTORY_DATA_DIRS = (
    "versions",
    "source_changes",
    "schema_versions",
    "record_changes",
    "package_changes",
    "file_changes",
    "logs",
)
# The replication journal and its state (object_replication_journal) are
# never backed up and never restored or pruned: a restored journal would lie
# about history. It is not in RUNTIME_DATA_DIRS, so _validate_member refuses
# an archive that carries it and restore's prune never walks it;
# tests/test_replication_journal.py pins both.
REPLICATION_DATA_DIR = object_replication_journal.REPLICATION_DIR
USER_FILES_RECORDS_MEMBER = "data/collections/files/records.tsv"
USER_FILES_PREFIX = "data/user_files/"
SKIP_PARTS = {"__pycache__", ".git", ".venv", "node_modules"}
SKIP_SUFFIXES = (".pyc", ".pyo", ".tmp", ".lock")
RESTORE_POINT_LABEL_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")


class BackupError(Exception):
    """Base exception for backup operations."""


class BackupRestoreError(BackupError):
    """Raised when a backup cannot be safely restored."""


@dataclass(frozen=True)
class BackupSummary:
    path: str
    format_version: int
    created_at: str
    files: int
    bytes: int
    entries: list[str]
    warnings: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BackupVerification:
    path: str
    ok: bool
    format_version: int | None
    files: int
    bytes: int
    entries: list[str]
    errors: list[str]
    warnings: list[str]
    manifest: dict[str, Any] | None
    # `files` records in the archive whose bytes are not in it, as
    # "files/<id> (owner <owner>)". The archive can be sound (ok) and still
    # restore to records that answer 404 "File bytes missing".
    missing_file_bytes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RestoreSummary:
    backup_path: str
    objects_dir: str
    data_dir: str
    files: int
    bytes: int
    overwritten: bool
    pruned_files: int = 0
    pruned_dirs: int = 0
    scoped: bool = False
    selected: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def create_runtime_backup(
    output_path: Path | str,
    *,
    objects_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    created_at: str | None = None,
) -> BackupSummary:
    """Create a tar/gzip archive containing object source and runtime data."""
    output = Path(output_path)
    objects_path = _objects_dir(objects_dir)
    data_path = _data_dir(data_dir)
    timestamp = created_at or _utc_timestamp()

    members: list[tuple[Path, PurePosixPath]] = []
    warnings: list[str] = []
    entries: list[str] = []
    file_count = 0
    byte_count = 0

    for source_path, archive_root in _runtime_sources(objects_path, data_path):
        if not source_path.exists():
            continue
        if archive_root.as_posix().removeprefix("data/") in RUNTIME_DATA_FILES:
            if source_path.is_file():
                entries.append(archive_root.as_posix())
                members.append((source_path, archive_root))
                file_count += 1
                byte_count += source_path.stat().st_size
            continue
        if not source_path.is_dir():
            warnings.append(f"skipped non-directory source: {archive_root.as_posix()}")
            continue

        entries.append(archive_root.as_posix())
        for path, archive_name in _iter_backup_members(source_path, archive_root):
            members.append((path, archive_name))
            if path.is_file():
                file_count += 1
                byte_count += path.stat().st_size

    if file_count == 0:
        warnings.append("backup contains no runtime files")

    manifest = {
        "format_version": BACKUP_FORMAT_VERSION,
        "created_at": timestamp,
        "type": "dbbasic-runtime",
        "entries": entries,
        "files": file_count,
        "bytes": byte_count,
        "notes": [
            "deployment secrets are not included",
            "identity: users.tsv and accounts.tsv only; credentials, sessions, "
            "api keys and service keys are not included",
            "systemd service files are not included",
            "git history and virtualenvs are not included",
        ],
        "warnings": warnings,
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(output, "w:gz", format=tarfile.PAX_FORMAT) as archive:
        _add_manifest(archive, manifest)
        for path, archive_name in members:
            _add_path(archive, path, archive_name)

    return BackupSummary(
        path=str(output),
        format_version=BACKUP_FORMAT_VERSION,
        created_at=timestamp,
        files=file_count,
        bytes=byte_count,
        entries=entries,
        warnings=warnings,
    )


def create_runtime_restore_point(
    label: str,
    *,
    objects_dir: Path | str | None = None,
    data_dir: Path | str | None = None,
    backups_dir: Path | str | None = None,
    created_at: str | None = None,
) -> BackupSummary:
    """Create a named runtime backup under the configured restore-point directory."""
    clean_label = _restore_point_label(label)
    timestamp = created_at or _utc_timestamp()
    output_dir = _backups_dir(backups_dir, data_dir=data_dir)
    output_path = output_dir / f"{_backup_filename_timestamp(timestamp)}-{clean_label}.tar.gz"
    return create_runtime_backup(
        output_path,
        objects_dir=objects_dir,
        data_dir=data_dir,
        created_at=timestamp,
    )


def verify_runtime_backup(backup_path: Path | str) -> BackupVerification:
    """Inspect a runtime backup archive without extracting it."""
    path = Path(backup_path)
    errors: list[str] = []
    warnings: list[str] = []
    manifest: dict[str, Any] | None = None
    entries: set[str] = set()
    file_count = 0
    byte_count = 0
    file_names: set[str] = set()
    missing_file_bytes: list[str] = []

    try:
        with tarfile.open(path, "r:*") as archive:
            manifest = _read_manifest(archive, errors)
            for member in archive.getmembers():
                if member.name == MANIFEST_NAME:
                    continue
                errors.extend(_validate_member(member))
                root = _member_entry(member.name)
                if root is not None:
                    entries.add(root)
                if member.isfile():
                    file_count += 1
                    byte_count += member.size
                    file_names.add(member.name)
            if USER_FILES_RECORDS_MEMBER in file_names:
                missing_file_bytes = _missing_file_bytes(
                    archive.extractfile(USER_FILES_RECORDS_MEMBER), file_names)
    except (tarfile.TarError, OSError) as exc:
        errors.append(f"cannot read backup archive: {exc}")
    warnings.extend(
        f"file record {name} has no bytes in this backup; a restore would "
        f"answer 404 \"File bytes missing\" for it"
        for name in missing_file_bytes)

    format_version = None
    if manifest is not None:
        format_version = _manifest_int(manifest.get("format_version"))
        if format_version != BACKUP_FORMAT_VERSION:
            errors.append(f"unsupported backup format version: {format_version}")
        if _manifest_int(manifest.get("files")) != file_count:
            errors.append("manifest file count does not match archive")
        if _manifest_int(manifest.get("bytes")) != byte_count:
            errors.append("manifest byte count does not match archive")
        warnings.extend(str(warning) for warning in manifest.get("warnings", []))

    return BackupVerification(
        path=str(path),
        ok=not errors,
        format_version=format_version,
        files=file_count,
        bytes=byte_count,
        entries=sorted(entries),
        errors=errors,
        warnings=warnings,
        manifest=manifest,
        missing_file_bytes=missing_file_bytes,
    )


def _missing_file_bytes(handle: Any, file_names: set[str]) -> list[str]:
    """`files` records (from the archived records.tsv) with no
    data/user_files/<owner>/<id> member in the archive."""
    if handle is None:
        return []
    import object_backup_index

    try:
        rows = object_backup_index._parse_tsv_by_id(handle.read())
    except Exception:  # noqa: BLE001 -- an unparseable table is reported by its own checks
        return []
    missing = []
    for record_id, row in sorted(rows.items()):
        owner = str(row.get("owner_id") or "")
        if f"{USER_FILES_PREFIX}{owner}/{record_id}" not in file_names:
            missing.append(f"files/{record_id} (owner {owner})")
    return missing


def read_backup_member(backup_path: Path | str, member_name: str) -> bytes | None:
    """Return the bytes of one archive member, or None if it is not present.

    ``member_name`` is expected to be an internal archive relpath produced by
    server code (e.g. "data/collections/notes/records.tsv"), not raw user
    input — but it is still validated defensively against traversal.
    """
    _safe_archive_path(member_name)
    with tarfile.open(backup_path, "r:*") as archive:
        try:
            member = archive.getmember(member_name)
        except KeyError:
            return None
        extracted = archive.extractfile(member)
        if extracted is None:
            return None
        return extracted.read()


def _normalize_select(select: Sequence[str]) -> list[str]:
    normalized: list[str] = []
    for raw in select:
        cleaned = str(raw).strip("/")
        if not (cleaned == "objects" or cleaned.startswith("objects/")
                or cleaned == "data" or cleaned.startswith("data/")):
            raise BackupRestoreError(f"invalid restore selector: {raw!r}")
        normalized.append(cleaned)
    return normalized


def _member_selected(name: str, selectors: list[str]) -> bool:
    for selector in selectors:
        if name == selector or name.startswith(selector + "/"):
            return True
    return False


def is_permission_audit_member(name: str) -> bool:
    """True for data/permissions/audit.jsonl and its rotated segments.

    A rollback (package restore) keeps these as they are on disk: the audit
    trail records what happened since the snapshot, the rollback included.
    """
    parts = PurePosixPath(name).parts
    return (
        len(parts) == 3
        and parts[:2] == ("data", "permissions")
        and parts[2].startswith("audit")
    )


def is_identity_registry_member(name: str) -> bool:
    """True for data/identity/users.tsv and data/identity/accounts.tsv.

    A package rollback keeps the registry as it is now: rolling it back
    would re-activate a user disabled since the snapshot (whose password,
    not in the archive, still works) and give back roles removed since.
    """
    return name in {f"data/{member}" for member in RUNTIME_DATA_FILES}


def is_history_member(name: str) -> bool:
    """True for a file under one of HISTORY_DATA_DIRS (data/versions/...).

    A package rollback keeps these as they are on disk: a history records
    what happened since the snapshot, and the rollback is added to it as a
    new entry instead of rewinding it.
    """
    parts = PurePosixPath(name).parts
    return len(parts) >= 3 and parts[0] == "data" and parts[1] in HISTORY_DATA_DIRS


def is_replication_member(name: str) -> bool:
    """True for anything under data/replication/: never restored."""
    parts = PurePosixPath(name).parts
    return len(parts) >= 2 and parts[0] == "data" and parts[1] == REPLICATION_DATA_DIR


def is_package_restore_preserved(name: str) -> bool:
    """What POST /packages/{id}/restore leaves as it is on disk."""
    return (
        is_permission_audit_member(name)
        or is_identity_registry_member(name)
        or is_history_member(name)
        or is_replication_member(name)
    )


class _ReplicationRestoreGuard:
    """A restore writes replicated records files as raw bytes, behind the
    journal's back (replication plan, row 11). So: each such file is written
    or pruned holding its records file lock, and the first one that changes
    starts a new epoch ("restore") before it is touched, and the restore's
    end starts another, so a follower that read anything in between reseeds
    too. Inert when replication is off.

    The first epoch sets restore_in_progress in replication/state.json and
    the second clears it; the restore lock is held from before the first
    records lock to the end. A restore killed in between (kill -9, power)
    leaves the flag set and the lock free: the next server start finishes
    it (object_replication_journal.finish_interrupted_restore)."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.bumped = False
        self._held = contextlib.ExitStack()
        self._locked = False

    @staticmethod
    def collection(name: str) -> str | None:
        parts = PurePosixPath(name).parts
        if (len(parts) == 4 and parts[:2] == ("data", "collections") and parts[3] == "records.tsv"
                and object_replication_journal.is_replicated(parts[2])):
            return parts[2]
        return None

    def preflight(self, changes: Iterable[tuple[str, Path, bytes | None]]) -> None:
        """Refuse now, before the restore changes any file, what changing()
        would refuse part way: a follower's collection, or a box that is not
        the primary (fenced: its writes belong on the new primary). Checked
        again under the locks by changing()."""
        changed = [collection for name, destination, after in changes
                   if (collection := self.collection(name)) is not None
                   and _current_bytes(destination) != after]
        if not changed:
            return
        import object_replication

        for collection in changed:
            if object_replication.follows(collection):
                object_replication.refuse_follower_write(collection)
        role = object_replication.stored_role(self.data_dir)
        if role not in (None, object_replication_journal.ROLE_PRIMARY):
            raise BackupRestoreError(
                f"restore refused by replication: this box is {role}; it does not start epochs")
        if object_replication.held_for_newer_primary(self.data_dir):
            state = object_replication_journal.read_state(self.data_dir) or {}
            raise BackupRestoreError(
                "restore refused by replication: "
                f"{object_replication_journal.NewerPrimarySeenError(state.get('newer_primary_seen') or {})}")

    @contextmanager
    def changing(self, name: str, destination: Path, after: bytes | None) -> Iterator[None]:
        collection = self.collection(name)
        if collection is None:
            yield
            return
        import object_records
        import object_replication

        if object_replication.follows(collection) and _current_bytes(destination) != after:
            # A follower's copy is the primary's to change: refused before the
            # first lock (FollowerReadOnlyError, 409 naming the primary).
            object_replication.refuse_follower_write(collection)

        if not self._locked:
            # Lock order: the restore lock, then records locks, then the journal's.
            self._held.enter_context(object_replication_journal.restore_lock(self.data_dir))
            self._locked = True
        with object_records._records_file_lock(destination):
            if _current_bytes(destination) != after and not self.bumped:
                self._bump(in_progress=True)
            yield

    def _bump(self, *, in_progress: bool) -> None:
        try:
            object_replication_journal.bump_epoch(self.data_dir, "restore",
                                                  restore_in_progress=in_progress)
        except object_replication_journal.ReplicationError as exc:
            raise BackupRestoreError(f"restore refused by replication: {exc}") from exc
        self.bumped = True

    def finish(self) -> None:
        with self._held:
            if self.bumped:
                self._bump(in_progress=False)


def restore_runtime_backup(
    backup_path: Path | str,
    *,
    objects_dir: Path | str,
    data_dir: Path | str,
    overwrite: bool = False,
    prune_extra: bool = False,
    select: Sequence[str] | None = None,
    preserve: Callable[[str], bool] | None = None,
    on_change: Callable[[str, bytes | None, bytes | None], None] | None = None,
    policy_check: Callable[[], None] | None = None,
) -> RestoreSummary:
    """Restore a runtime backup into explicit object and data directories.

    ``select``, when provided, scopes the restore to archive members whose
    name equals one of the selectors or is nested under one (e.g.
    "data/collections/notes"). Combining ``select`` with ``prune_extra`` is
    refused — pruning is a whole-instance operation.

    ``preserve``, when provided, names archive-relative files (e.g.
    "data/permissions/audit.jsonl") that keep their current contents: the
    archive's copy is not written and the file on disk is not pruned.

    ``on_change``, when provided, is called as ``on_change(name, before,
    after)`` just before a file whose contents the restore actually changes
    is written or pruned: ``name`` is archive-relative, ``before`` is what is
    on disk (None when nothing is) and ``after`` the archive's copy (None
    when the file is pruned). Files rewritten with identical bytes are not
    reported. Callers use it to add the restore to the histories.

    ``policy_check``, when provided, is called under the policy writers'
    lock before anything is changed, and the lock is held until the last
    file is written: a caller that confirmed a policy difference re-checks
    it there (raising refuses the restore), so no save lands in between.
    """
    if prune_extra and not overwrite:
        raise BackupRestoreError("prune_extra requires overwrite=True")
    if select is not None and prune_extra:
        raise BackupRestoreError("select cannot be combined with prune_extra")

    selectors = _normalize_select(select) if select is not None else None

    backup = Path(backup_path)
    objects_path = Path(objects_dir)
    data_path = Path(data_dir)
    verification = verify_runtime_backup(backup)
    if not verification.ok:
        raise BackupRestoreError("; ".join(verification.errors))

    selected_count = 0
    planned: list[tuple[tarfile.TarInfo, Path]] = []
    with tarfile.open(backup, "r:*") as archive:
        for member in archive.getmembers():
            if member.name == MANIFEST_NAME:
                continue
            if preserve is not None and member.isfile() and preserve(member.name):
                continue
            if selectors is not None:
                if not _member_selected(member.name, selectors):
                    continue
                selected_count += 1
            destination = _member_destination(member.name, objects_path, data_path)
            planned.append((member, destination))
            if member.isdir():
                if destination.exists() and not destination.is_dir():
                    raise BackupRestoreError(f"restore target is not a directory: {destination}")
                continue
            if destination.exists() and not overwrite:
                raise BackupRestoreError(f"restore target already exists: {destination}")

        if selectors is not None and selected_count == 0:
            raise BackupRestoreError(
                f"no files in the backup match the selection: {', '.join(selectors)}"
            )

        # Under the policy writers' lock (object_permission_store.
        # policy_write_lock): a restore may write or prune policy.json, and
        # no other writer may save it between ``policy_check`` (the caller's
        # re-check of the policy difference it confirmed) and the writes.
        import object_permission_store  # here: object_permission_store is not needed to read a backup

        with object_permission_store.policy_write_lock(data_path):
            if policy_check is not None:
                policy_check()
            guard = _ReplicationRestoreGuard(data_path)
            keep_paths = {destination.resolve(strict=False) for _, destination in planned}
            # What replication would refuse is refused before any file changes:
            # pruning goes deepest first in directory-listing order, so a refusal
            # met part way would come after other files were already deleted.
            guard.preflight(_replicated_changes(archive, planned, data_path, keep_paths,
                                                prune_extra=prune_extra, preserve=preserve))
            try:
                pruned_files = 0
                pruned_dirs = 0
                if prune_extra:
                    pruned_files, pruned_dirs = _prune_extra_runtime_paths(
                        objects_path,
                        data_path,
                        keep_paths,
                        preserve=preserve,
                        on_change=on_change,
                        guard=guard,
                    )

                restored_files = 0
                restored_bytes = 0
                for member, destination in planned:
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                        _chmod_from_member(destination, member)
                        continue

                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise BackupRestoreError(f"cannot read archive member: {member.name}")
                    payload = extracted.read()
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with guard.changing(member.name, destination, payload):
                        if on_change is not None:
                            before = _current_bytes(destination)
                            if before != payload:
                                on_change(member.name, before, payload)
                        _write_restored_file(destination, payload, member)
                    restored_files += 1
                    restored_bytes += member.size
            finally:
                guard.finish()

    return RestoreSummary(
        backup_path=str(backup),
        objects_dir=str(objects_path),
        data_dir=str(data_path),
        files=restored_files,
        bytes=restored_bytes,
        overwritten=overwrite,
        pruned_files=pruned_files,
        pruned_dirs=pruned_dirs,
        scoped=selectors is not None,
        selected=selected_count,
    )


def _objects_dir(value: Path | str | None) -> Path:
    if value is not None:
        return Path(value)
    return Path(os.environ.get(OBJECTS_DIR_ENV, DEFAULT_OBJECTS_DIR))


def _data_dir(value: Path | str | None) -> Path:
    if value is not None:
        return Path(value)
    return Path(os.environ.get(DATA_DIR_ENV, DEFAULT_DATA_DIR))


def _backups_dir(value: Path | str | None, *, data_dir: Path | str | None) -> Path:
    if value is not None:
        return Path(value)
    env_value = os.environ.get(BACKUPS_DIR_ENV)
    if env_value:
        return Path(env_value)
    return _data_dir(data_dir) / BACKUPS_DIR


def _restore_point_label(value: str) -> str:
    label = str(value).strip().lower()
    if not RESTORE_POINT_LABEL_RE.fullmatch(label):
        raise BackupRestoreError(f"invalid restore point label: {value!r}")
    return label


def _backup_filename_timestamp(timestamp: str) -> str:
    compact = timestamp.replace("+00:00", "Z")
    compact = compact.replace("-", "").replace(":", "").replace(".", "")
    compact = compact.replace("+", "")
    if not compact.endswith("Z"):
        compact = f"{compact}Z"
    return compact


def _runtime_sources(objects_dir: Path, data_dir: Path) -> list[tuple[Path, PurePosixPath]]:
    sources = [(objects_dir, PurePosixPath("objects"))]
    for name in RUNTIME_DATA_DIRS:
        sources.append((data_dir / name, PurePosixPath("data") / name))
    for name in RUNTIME_DATA_FILES:
        sources.append((data_dir / name, PurePosixPath("data") / name))
    return sources


def _restore_roots(objects_dir: Path, data_dir: Path) -> list[Path]:
    return [objects_dir, *(data_dir / name for name in RUNTIME_DATA_DIRS)]


def _prune_extra_runtime_paths(
    objects_dir: Path,
    data_dir: Path,
    keep_paths: set[Path],
    *,
    preserve: Callable[[str], bool] | None = None,
    on_change: Callable[[str, bytes | None, bytes | None], None] | None = None,
    guard: _ReplicationRestoreGuard | None = None,
) -> tuple[int, int]:
    pruned_files = 0
    pruned_dirs = 0
    for root in _restore_roots(objects_dir, data_dir):
        if not root.exists() or not root.is_dir():
            continue
        archive_root = (
            PurePosixPath("objects") if root == objects_dir
            else PurePosixPath("data") / root.relative_to(data_dir).as_posix()
        )
        paths = sorted(root.rglob("*"), key=lambda path: len(path.parts), reverse=True)
        for path in paths:
            if path.resolve(strict=False) in keep_paths:
                continue
            if path.name.startswith(".") and path.suffix == ".lock" and not path.is_symlink():
                # A writers' lock file (the policy's is held by this very
                # restore): never data, never in a backup (_should_skip), and
                # deleting one while held would let a second writer lock a
                # new file beside the old.
                continue
            if (
                preserve is not None
                and not path.is_symlink()
                and path.is_file()
                and preserve((archive_root / path.relative_to(root).as_posix()).as_posix())
            ):
                continue
            if path.is_symlink() or path.is_file():
                name = (archive_root / path.relative_to(root).as_posix()).as_posix()
                changing = (guard.changing(name, path, None) if guard is not None
                            and not path.is_symlink() else contextlib.nullcontext())
                with changing:
                    if on_change is not None and not path.is_symlink():
                        on_change(name, _current_bytes(path), None)
                    path.unlink()
                pruned_files += 1
                continue
            if path.is_dir():
                try:
                    path.rmdir()
                except OSError:
                    continue
                pruned_dirs += 1
    return pruned_files, pruned_dirs


def _replicated_changes(archive: tarfile.TarFile, planned: list[tuple[tarfile.TarInfo, Path]],
                        data_path: Path, keep_paths: set[Path], *, prune_extra: bool,
                        preserve: Callable[[str], bool] | None,
                        ) -> list[tuple[str, Path, bytes | None]]:
    """The replicated records files a restore would write or prune, as
    (archive name, destination, bytes after; None when pruned)."""
    changes: list[tuple[str, Path, bytes | None]] = []
    for member, destination in planned:
        if member.isfile() and _ReplicationRestoreGuard.collection(member.name) is not None:
            extracted = archive.extractfile(member)
            changes.append((member.name, destination,
                            extracted.read() if extracted is not None else None))
    if prune_extra:
        for path in sorted((data_path / "collections").glob("*/records.tsv")):
            name = f"data/collections/{path.parent.name}/records.tsv"
            if path.resolve(strict=False) in keep_paths or (preserve is not None
                                                            and preserve(name)):
                continue
            changes.append((name, path, None))
    return changes


def _current_bytes(path: Path) -> bytes | None:
    """What a regular file holds now; None for nothing, a link or a directory."""
    if path.is_symlink() or not path.is_file():
        return None
    return path.read_bytes()


def _iter_backup_members(
    source_root: Path,
    archive_root: PurePosixPath,
) -> list[tuple[Path, PurePosixPath]]:
    members: list[tuple[Path, PurePosixPath]] = [(source_root, archive_root)]
    children = sorted(source_root.rglob("*"), key=lambda path: path.relative_to(source_root).as_posix())
    for path in children:
        if _should_skip(path, source_root):
            continue
        relative = path.relative_to(source_root).as_posix()
        members.append((path, archive_root / relative))
    return members


def _should_skip(path: Path, source_root: Path) -> bool:
    relative = path.relative_to(source_root)
    parts = relative.parts
    if any(part in SKIP_PARTS for part in parts):
        return True
    if any(part.startswith(".") for part in parts):
        return True
    if path.suffix in SKIP_SUFFIXES:
        return True
    return not (path.is_dir() or path.is_file())


def _add_manifest(archive: tarfile.TarFile, manifest: dict[str, Any]) -> None:
    payload = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    info = tarfile.TarInfo(MANIFEST_NAME)
    info.size = len(payload)
    info.mode = 0o644
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    _normalize_tarinfo(info)
    archive.addfile(info, io.BytesIO(payload))


def _add_path(archive: tarfile.TarFile, path: Path, archive_name: PurePosixPath) -> None:
    info = archive.gettarinfo(str(path), arcname=archive_name.as_posix())
    _normalize_tarinfo(info)
    if path.is_dir():
        archive.addfile(info)
        return
    with path.open("rb") as file_obj:
        archive.addfile(info, file_obj)


def _normalize_tarinfo(info: tarfile.TarInfo) -> None:
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    info.pax_headers = {}


def _read_manifest(archive: tarfile.TarFile, errors: list[str]) -> dict[str, Any] | None:
    try:
        member = archive.getmember(MANIFEST_NAME)
    except KeyError:
        errors.append("backup manifest is missing")
        return None

    manifest_file = archive.extractfile(member)
    if manifest_file is None:
        errors.append("backup manifest cannot be read")
        return None

    try:
        payload = json.loads(manifest_file.read().decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        errors.append(f"backup manifest is invalid JSON: {exc}")
        return None

    if not isinstance(payload, dict):
        errors.append("backup manifest must be a JSON object")
        return None
    return payload


def _validate_member(member: tarfile.TarInfo) -> list[str]:
    errors: list[str] = []
    try:
        path = _safe_archive_path(member.name)
    except BackupRestoreError as exc:
        return [str(exc)]

    if member.issym() or member.islnk():
        errors.append(f"archive member uses links: {member.name}")
    elif not (member.isfile() or member.isdir()):
        errors.append(f"archive member has unsupported type: {member.name}")

    parts = path.parts
    if not parts:
        errors.append("archive member has empty name")
    elif parts[0] == "objects":
        pass
    elif parts[0] == "data":
        if len(parts) == 1:
            pass
        elif parts[1] in RUNTIME_DATA_DIRS:
            pass
        elif "/".join(parts[1:]) in RUNTIME_DATA_FILES or (
                member.isdir() and "/".join(parts[1:]) == "identity"):
            pass
        else:
            errors.append(f"archive member uses unsupported data directory: {member.name}")
    else:
        errors.append(f"archive member is outside runtime backup roots: {member.name}")

    return errors


def _safe_archive_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if not name or path.is_absolute():
        raise BackupRestoreError(f"unsafe archive member path: {name!r}")
    if any(part in {"", ".", ".."} for part in path.parts):
        raise BackupRestoreError(f"unsafe archive member path: {name!r}")
    return path


def _member_entry(name: str) -> str | None:
    try:
        path = _safe_archive_path(name)
    except BackupRestoreError:
        return None
    if path.parts[0] == "objects":
        return "objects"
    if path.parts[0] == "data" and len(path.parts) > 1:
        return f"data/{path.parts[1]}"
    return None


def _member_destination(name: str, objects_dir: Path, data_dir: Path) -> Path:
    path = _safe_archive_path(name)
    parts = path.parts
    if parts[0] == "objects":
        destination = objects_dir.joinpath(*parts[1:])
        _ensure_under(destination, objects_dir)
        return destination

    if parts[0] == "data":
        if len(parts) == 1:
            destination = data_dir
        elif parts[1] in RUNTIME_DATA_DIRS or "/".join(parts[1:]) in RUNTIME_DATA_FILES \
                or parts[1:] == ("identity",):
            destination = data_dir.joinpath(*parts[1:])
        else:
            raise BackupRestoreError(f"unsupported data directory in backup: {name}")
        _ensure_under(destination, data_dir)
        return destination

    raise BackupRestoreError(f"unsupported backup root: {name}")


def _ensure_under(path: Path, root: Path) -> None:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise BackupRestoreError(f"restore target escapes runtime root: {path}") from exc


def _write_restored_file(destination: Path, payload: bytes, member: tarfile.TarInfo) -> None:
    temp_path = destination.with_name(f".{destination.name}.restore.tmp")
    # Whatever is at the temp path (a stale temp, or a planted symlink) is
    # removed, never followed; O_EXCL|O_NOFOLLOW refuses one that reappears.
    temp_path.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(temp_path, flags, 0o600), "wb") as file_obj:
        file_obj.write(payload)
    temp_path.replace(destination)
    _chmod_from_member(destination, member)


def _chmod_from_member(path: Path, member: tarfile.TarInfo) -> None:
    mode = member.mode & 0o777
    if mode:
        path.chmod(mode)


def _manifest_int(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _refuse_restore_on_fenced_box(data_dir: Path) -> None:
    """A box that is not the primary (fenced, a follower, a primary held by a
    newer one, or a state file that cannot be read) takes no restore from the
    command line, the same refusal the HTTP route gives, from the same
    predicate (object_replication.not_primary_here). Before this the guard
    refused only what touched a replicated records file, so a restore that
    changed none of them still pruned the box's other files while its writes
    belonged on the new primary. Checked before any file is read or changed;
    no state file (replication never ran here) is no refusal, and it is read
    even when replication is switched off, so a stale fenced state still
    blocks."""
    import object_replication

    why = object_replication.not_primary_here(data_dir)
    if why is None:
        return
    if why == "unreadable":
        raise BackupRestoreError(
            f"{object_replication_journal.RESTORE_NOT_PRIMARY_MESSAGE} "
            "(replication/state.json cannot be read, so whether this box is the primary "
            "cannot be told; fix that file first)")
    raise BackupRestoreError(object_replication_journal.RESTORE_NOT_PRIMARY_MESSAGE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create, verify, and restore DBBASIC runtime backups.")
    subcommands = parser.add_subparsers(dest="command", required=True)

    create = subcommands.add_parser("create", help="create a runtime backup")
    create.add_argument("output", type=Path)
    create.add_argument("--objects-dir", type=Path)
    create.add_argument("--data-dir", type=Path)
    create.add_argument("--json", action="store_true")

    verify = subcommands.add_parser("verify", help="verify a runtime backup")
    verify.add_argument("backup", type=Path)
    verify.add_argument("--json", action="store_true")

    restore = subcommands.add_parser("restore", help="restore a runtime backup")
    restore.add_argument("backup", type=Path)
    restore.add_argument("--objects-dir", type=Path, required=True)
    restore.add_argument("--data-dir", type=Path, required=True)
    restore.add_argument("--overwrite", action="store_true")
    restore.add_argument("--prune-extra", action="store_true")
    restore.add_argument("--collection", action="append", default=[])
    restore.add_argument("--only", action="append", default=[])
    restore.add_argument(
        "--preview", action="store_true",
        help="print what the restore would change and write nothing: with one "
             "--collection, its records; otherwise the permission-policy difference",
    )
    restore.add_argument(
        "--yes", action="store_true",
        help="apply an --overwrite restore that changes the permission policy "
             "without asking (non-interactive use); the difference is still printed",
    )
    restore.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    try:
        if args.command == "create":
            result = create_runtime_backup(
                args.output,
                objects_dir=args.objects_dir,
                data_dir=args.data_dir,
            )
            _print_result(result.to_dict(), json_output=args.json)
            return 0
        if args.command == "verify":
            result = verify_runtime_backup(args.backup)
            _print_result(result.to_dict(), json_output=args.json)
            if not result.ok:
                return 1
            # Sound but incomplete: file records whose bytes are not in it.
            return 2 if result.missing_file_bytes else 0
        if args.command == "restore":
            select = [f"data/collections/{name}" for name in args.collection] + list(args.only)
            if args.preview and not args.collection and not args.only:
                diff, diff_hash = _restore_policy_diff(args)
                _print_policy_diff(diff, diff_hash, json_output=args.json)
                return 0
            if args.preview:
                if len(args.collection) != 1 or args.only:
                    raise BackupRestoreError(
                        "--preview requires exactly one --collection and no --only paths"
                    )
                import object_backup_index
                import object_collections

                collection = args.collection[0]
                if not object_collections.validate_collection_name(collection):
                    raise BackupRestoreError(f"invalid collection name: {collection!r}")
                member_name = f"data/collections/{collection}/records.tsv"
                archived_raw = read_backup_member(args.backup, member_name)
                live_raw = object_backup_index._live_records_tsv(collection, data_dir=args.data_dir)
                backup_rows = object_backup_index._parse_tsv_by_id(archived_raw)
                live_rows = object_backup_index._parse_tsv_by_id(live_raw)
                diff = object_backup_index._diff_records(backup_rows, live_rows)
                result = {
                    "target": {"kind": "collection", "name": collection},
                    "backup_id": str(args.backup),
                    "present_in_backup": archived_raw is not None,
                    **diff,
                }
                _print_result(result, json_output=args.json)
                return 0
            _refuse_restore_on_fenced_box(_data_dir(args.data_dir))
            refused = object_data_dir_fs.cli_guard(_data_dir(args.data_dir))
            if refused is not None:
                return refused
            policy_diff: dict[str, Any] | None = None
            policy_check = None
            if args.overwrite:
                # Only an overwrite can replace a live policy: show what it
                # changes in who may do what, and apply it only when
                # confirmed. Fail closed when it cannot be computed.
                policy_diff, diff_hash = _restore_policy_diff(args, select=select or None)
                if policy_diff["changed"]:
                    if not args.json:
                        _print_policy_diff(policy_diff, diff_hash, json_output=False)
                    if not args.yes and not _confirmed_interactively(args):
                        raise _PolicyNotConfirmed(policy_diff, diff_hash)

                confirmed_hash = diff_hash

                def policy_check() -> None:
                    # Under the policy writers' lock, held until the last
                    # write: a policy saved since the difference was shown
                    # (and confirmed) refuses the restore.
                    again, again_hash = _restore_policy_diff(args, select=select or None)
                    if again_hash != confirmed_hash:
                        raise _PolicyNotConfirmed(again, again_hash)
            result = restore_runtime_backup(
                args.backup,
                objects_dir=args.objects_dir,
                data_dir=args.data_dir,
                overwrite=args.overwrite,
                prune_extra=args.prune_extra,
                select=select or None,
                policy_check=policy_check,
            )
            output = result.to_dict()
            if policy_diff is not None and args.json:
                output["policy_diff"] = policy_diff
            _print_result(output, json_output=args.json)
            return 0
    except _PolicyNotConfirmed as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "policy_diff": exc.diff,
                              "policy_diff_hash": exc.diff_hash}, indent=2))
        else:
            print(f"ERROR: {exc}")
        return 1
    except BackupError as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"ERROR: {exc}")
        return 1

    return 1


class _PolicyNotConfirmed(BackupError):
    def __init__(self, diff: dict[str, Any], diff_hash: str):
        loosens = " and LOOSENS it" if diff.get("loosens") else ""
        super().__init__(
            f"the restore changes the permission policy{loosens}; nothing was restored. "
            "Check the difference (restore --preview) and re-run with --yes to apply it"
        )
        self.diff = diff
        self.diff_hash = diff_hash


def _restore_policy_diff(
    args: argparse.Namespace, *, select: Sequence[str] | None = None
) -> tuple[dict[str, Any], str]:
    import object_policy_diff

    try:
        diff = object_policy_diff.restore_policy_diff(
            args.backup, args.data_dir, select=select, prune=bool(args.prune_extra),
        )
    except object_policy_diff.PolicyDiffError as exc:
        raise BackupRestoreError(
            f"restore refused: the permission-policy difference cannot be computed ({exc})"
        ) from exc
    return diff, object_policy_diff.policy_diff_hash(diff, backup=Path(args.backup).name)


def _print_policy_diff(diff: dict[str, Any], diff_hash: str, *, json_output: bool) -> None:
    import object_policy_diff

    if json_output:
        print(json.dumps({"policy_diff": diff, "policy_diff_hash": diff_hash}, indent=2))
        return
    print(object_policy_diff.format_policy_diff(diff))


def _confirmed_interactively(args: argparse.Namespace) -> bool:
    """Ask on a terminal; anything but "yes", or no terminal, is a no."""
    import sys

    if args.json or not sys.stdin.isatty():
        return False
    try:
        answer = input("Apply this restore and its policy change? Type 'yes' to continue: ")
    except EOFError:
        return False
    return answer.strip().lower() == "yes"


def _print_result(result: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(result, indent=2))
        return

    for key, value in result.items():
        print(f"{key}: {value}")


if __name__ == "__main__":
    raise SystemExit(main())
