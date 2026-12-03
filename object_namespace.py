"""Object source discovery and object ID resolution.

This module is intentionally small and standalone while the public package
layout is being decided. It is the shared namespace contract for the daemon,
future HTTP server, tests, and companion tools.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Literal


DEFAULT_OBJECTS_DIR = "objects"
OBJECTS_DIR_ENV = "DBBASIC_OBJECTS_DIR"
OVERRIDES_DIR_ENV = "DBBASIC_OVERRIDES_DIR"

_OBJECT_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_USER_OBJECT_RE = re.compile(r"^u_(\d+)_([A-Za-z][A-Za-z0-9_]{0,49})$")

# iter_object_sources() listings, one per (roots, override root) asked for.
# The value is (tree signature, sources); see _tree_signature for what the
# signature is and why it is enough, and iter_object_sources for when a
# listing is stored at all.
_SOURCES_CACHE: dict[tuple, tuple[tuple, tuple["ObjectSource", ...]]] = {}
_SOURCES_CACHE_LOCK = threading.Lock()
_SOURCES_CACHE_MAX_KEYS = 32
# A directory changed more recently than this when it was listed is not
# cached: a second change inside the filesystem's timestamp granularity would
# leave the same stat behind. The same margin object_identity's session cache
# uses, comfortably above coarse (4-10 ms) granularities.
_SOURCES_CACHE_RACY_NS = 50_000_000


@dataclass(frozen=True)
class ObjectSource:
    """A discovered object source file."""

    object_id: str
    path: Path
    relative_path: Path
    kind: Literal["system", "user", "override"]


def get_base_object_roots() -> list[Path]:
    """Return the package/system object roots (never the override root).

    This is the root packages install into and reconcile against. It is
    identical to the pre-override-support get_object_roots() body, so
    install/baseline/reconcile logic always operates on the pristine,
    upgradeable copy regardless of whether overrides are enabled.
    """
    configured = os.environ.get(OBJECTS_DIR_ENV)
    if configured:
        return [Path(configured)]
    return [Path(DEFAULT_OBJECTS_DIR)]


def get_override_root() -> Path | None:
    """Return the override root when DBBASIC_OVERRIDES_DIR is set, else None.

    Overrides are strictly opt-in: when the env var is unset or empty, this
    returns None and every override-aware code path behaves exactly as it
    did before overrides existed.
    """
    configured = os.environ.get(OVERRIDES_DIR_ENV)
    if configured:
        return Path(configured)
    return None


def get_object_roots() -> list[Path]:
    """Return object source roots in lookup order (override first, then base).

    When DBBASIC_OVERRIDES_DIR is unset this returns exactly
    get_base_object_roots() — a single-element list identical to the
    pre-override behavior of this function.
    """
    override = get_override_root()
    return ([override] if override is not None else []) + get_base_object_roots()


def validate_object_id(object_id: str) -> bool:
    """Return True when an object ID is safe to resolve."""
    if not isinstance(object_id, str):
        return False
    return bool(_OBJECT_ID_RE.fullmatch(object_id))


def parse_user_object_id(object_id: str) -> tuple[int, str] | None:
    """Parse `u_{user_id}_{name}` object IDs."""
    if not validate_object_id(object_id):
        return None

    match = _USER_OBJECT_RE.fullmatch(object_id)
    if not match:
        return None
    return int(match.group(1)), match.group(2)


def is_user_object_id(object_id: str) -> bool:
    """Return True when an object ID belongs to a user namespace."""
    return parse_user_object_id(object_id) is not None


def override_relative_path(object_id: str) -> Path | None:
    """Return the canonical override-root-relative path for an object ID.

    Mirrors the first candidate form used by _candidate_system_paths.
    Overrides only exist for system/package objects; user object IDs (and
    any other invalid ID) are not supported and return None.
    """
    if not validate_object_id(object_id) or is_user_object_id(object_id):
        return None
    if "_" in object_id:
        category, name = object_id.split("_", 1)
        return Path(category) / f"{name}.py"
    return Path(f"{object_id}.py")


def override_path(object_id: str) -> Path | None:
    """Return the absolute override path for an object ID, or None.

    None is returned when overrides are not enabled (no override root
    configured) or when the object ID is not a valid override target.
    """
    root = get_override_root()
    if root is None:
        return None
    relative = override_relative_path(object_id)
    if relative is None:
        return None
    return root / relative


def has_override(object_id: str) -> bool:
    """Return True when an override file exists for this object ID."""
    path = override_path(object_id)
    return path is not None and path.is_file()


def resolve_object_id(object_id: str, roots: Iterable[Path] | None = None) -> Path | None:
    """Resolve an object ID to an existing source file."""
    if not validate_object_id(object_id):
        return None

    search_roots = list(roots) if roots is not None else get_object_roots()

    parsed_user = parse_user_object_id(object_id)
    if parsed_user:
        user_id, name = parsed_user
        for root in search_roots:
            candidate = root / "users" / str(user_id) / f"{name}.py"
            if _is_allowed_source_file(candidate, root):
                return candidate
        return None

    for candidate in _candidate_system_paths(object_id, search_roots):
        # _is_allowed_source_file refuses a candidate that is not a file
        # before anything else, and still checks it (existence, then
        # containment) below. Asking first only skips resolving a missing
        # candidate against every root, which most lookups are.
        if not candidate.is_file():
            continue
        root = _candidate_root(candidate, search_roots)
        if root is not None and _is_allowed_source_file(candidate, root):
            return candidate

    for source in iter_object_sources(search_roots):
        if source.object_id == object_id:
            return source.path

    return None


def find_trigger_file(trigger_name: str, roots: Iterable[Path] | None = None) -> Path | None:
    """Find a known trigger object file under `objects/triggers/`."""
    if not _is_safe_source_stem(trigger_name):
        return None

    search_roots = list(roots) if roots is not None else get_object_roots()
    for root in search_roots:
        candidate = root / "triggers" / f"{trigger_name}.py"
        if _is_allowed_source_file(candidate, root):
            return candidate
    return None


def object_id_from_path(path: Path | str, root: Path | str) -> str:
    """Return the object ID represented by a source path under a root."""
    source_path = Path(path)
    source_root = Path(root)
    rel = _relative_to_root(source_path, source_root)
    return _object_id_from_relative(rel, source_path)


def _object_id_from_relative(rel: Path, source_path: Path) -> str:
    """object_id_from_path's mapping, for a path already checked to lie
    under its root (`rel` is the resolved path relative to the resolved
    root)."""
    if not _is_public_source_relative_path(rel):
        raise ValueError(f"Not a public object source: {source_path}")

    parts = rel.parts
    if parts[0] == "users":
        if len(parts) != 3:
            raise ValueError(f"Invalid user object source path: {source_path}")
        user_id = parts[1]
        name = Path(parts[2]).stem
        object_id = f"u_{user_id}_{name}"
    else:
        path_without_suffix = rel.with_suffix("")
        object_id = "_".join(path_without_suffix.parts)

    if not validate_object_id(object_id):
        raise ValueError(f"Invalid object ID derived from path: {object_id}")
    return object_id


def iter_object_sources(roots: Iterable[Path] | None = None) -> list[ObjectSource]:
    """List object source files from configured roots in deterministic order.

    The listing is a recursive glob of every root (about 16 ms for the 160
    objects of a 57-package install) and it used to run on every call: once
    per page for a site route the convention lookup misses, and again for
    every collection question a schema-less name raises. It depends only on
    which files and directories exist, so it is kept and re-used for as long
    as every directory it walked still has the stat it had (_tree_signature).

    Nothing in this process is told about writes: the server may be several
    workers, and the daemon, the package installer and an operator's editor
    all create and delete object files. Each call re-stats the directories
    (one stat each, a few dozen microseconds in all) and lists again when any
    of them moved. A listing is NOT stored when it cannot be trusted to show
    its own staleness: a directory changed within the last
    _SOURCES_CACHE_RACY_NS, or a symlink anywhere in the tree (a link's
    target can change without touching any directory walked here). Those
    calls simply list every time, as all calls did before.
    """
    search_roots = list(roots) if roots is not None else get_object_roots()
    override_root = get_override_root()
    try:
        key = (
            tuple(os.fspath(root) for root in search_roots),
            None if override_root is None else os.fspath(override_root),
        )
        cached = _SOURCES_CACHE.get(key)
    except TypeError:
        return _list_object_sources(search_roots, override_root)
    if cached is not None and _tree_signature_holds(cached[0]):
        return list(cached[1])

    # Signature first, listing second: a change that lands between the two
    # leaves a signature older than the listing, which the next call rejects.
    signature = _tree_signature(search_roots, override_root)
    listed_at = time.time_ns()
    sources = _list_object_sources(search_roots, override_root)
    with _SOURCES_CACHE_LOCK:
        if signature is not None and _tree_signature_settled(signature, listed_at):
            if key not in _SOURCES_CACHE and len(_SOURCES_CACHE) >= _SOURCES_CACHE_MAX_KEYS:
                _SOURCES_CACHE.clear()
            _SOURCES_CACHE[key] = (signature, tuple(sources))
        else:
            _SOURCES_CACHE.pop(key, None)
    return sources


def _tree_signature(roots: list[Path], override_root: Path | None) -> tuple | None:
    """Stat of every directory a listing of `roots` walks, or None when the
    tree holds something a stat cannot vouch for.

    One (path, _directory_stat) pair per directory. That is enough to notice
    every way the listing can change:

    - a file or directory created, deleted or renamed moves the mtime of the
      directory that holds it (a new subdirectory moves its parent's);
    - ctime moves with chmod and with utime, so a directory made unreadable,
      or one whose mtime a restore (rsync -a, tar) set back, still differs;
    - inode and device catch a root replaced, remounted or reached through a
      different working directory (roots may be relative paths), and an
      override root that starts or stops being one of the roots.

    A symlink is the exception: what it resolves to is decided outside the
    directories walked here, so a tree holding any is never cached (None).
    The walk follows what the glob follows: real directories, not links.
    """
    entries: list[tuple] = []
    if override_root is not None:
        text = os.fspath(override_root)
        entries.append((text, _directory_stat(text)))
    for root in roots:
        text = os.fspath(root)
        found = _directory_stat(text)
        entries.append((text, found))
        if found is None:
            continue
        pending = [text]
        while pending:
            directory = pending.pop()
            try:
                with os.scandir(directory) as scan:
                    for entry in scan:
                        if entry.is_symlink():
                            return None
                        if entry.is_dir(follow_symlinks=False):
                            entries.append((entry.path, _directory_stat(entry.path)))
                            pending.append(entry.path)
            except OSError:
                return None
    return tuple(entries)


def _directory_stat(path: str) -> tuple[int, int, int, int] | None:
    """(mtime_ns, ctime_ns, inode, device) of a directory; None when the
    path is missing or is not a directory (a listing skips both alike)."""
    try:
        info = os.stat(path)
    except OSError:
        return None
    if (info.st_mode & 0o170000) != 0o040000:
        return None
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)


def _tree_signature_holds(signature: tuple) -> bool:
    """True when every directory still has exactly the stat recorded."""
    for path, recorded in signature:
        if _directory_stat(path) != recorded:
            return False
    return True


def _tree_signature_settled(signature: tuple, listed_at_ns: int) -> bool:
    """False when any directory changed too recently for its stat to prove
    that nothing changed after it was listed."""
    for _path, recorded in signature:
        if recorded is not None and listed_at_ns - max(recorded[0], recorded[1]) < _SOURCES_CACHE_RACY_NS:
            return False
    return True


def _list_object_sources(
    search_roots: list[Path],
    override_root: Path | None,
) -> list[ObjectSource]:
    sources: list[ObjectSource] = []

    for root in search_roots:
        if not root.exists() or not root.is_dir():
            continue

        is_override_root = override_root is not None and _same_root(root, override_root)
        # The root is resolved once for the whole listing; every file is
        # still resolved, and checked against it, on its own. This used to
        # resolve the root and the file twice each per file (once here, once
        # again inside object_id_from_path) for the same answer.
        resolved_root = root.resolve(strict=False)

        for path in sorted(root.rglob("*.py"), key=lambda p: p.relative_to(root).as_posix()):
            try:
                rel = _relative_to_resolved_root(path, resolved_root)
                object_id = _object_id_from_relative(rel, path)
            except ValueError:
                continue

            kind: Literal["system", "user", "override"]
            if rel.parts[0] == "users":
                kind = "user"
            elif is_override_root:
                kind = "override"
            else:
                kind = "system"
            sources.append(
                ObjectSource(
                    object_id=object_id,
                    path=path,
                    relative_path=rel,
                    kind=kind,
                )
            )

    return sources


def _same_root(a: Path, b: Path) -> bool:
    return a.resolve(strict=False) == b.resolve(strict=False)


def _candidate_system_paths(object_id: str, roots: Iterable[Path]) -> list[Path]:
    candidates: list[Path] = []
    for root in roots:
        if "_" in object_id:
            category, name = object_id.split("_", 1)
            candidates.append(root / category / f"{name}.py")
        candidates.append(root / f"{object_id}.py")
    return candidates


def _candidate_root(candidate: Path, roots: Iterable[Path]) -> Path | None:
    for root in roots:
        try:
            _relative_to_root(candidate, root)
            return root
        except ValueError:
            continue
    return None


def _relative_to_root(path: Path, root: Path) -> Path:
    return _relative_to_resolved_root(path, root.resolve(strict=False))


def _relative_to_resolved_root(path: Path, resolved_root: Path) -> Path:
    """`path`, resolved now, relative to an already resolved root; raises
    ValueError when it lies outside."""
    resolved_path = path.resolve(strict=False)

    try:
        return resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"Path escapes object root: {path}") from exc


def _is_allowed_source_file(path: Path, root: Path) -> bool:
    if not path.exists() or not path.is_file():
        return False
    try:
        rel = _relative_to_root(path, root)
    except ValueError:
        return False
    return _is_public_source_relative_path(rel)


def _is_public_source_relative_path(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if rel.suffix != ".py":
        return False
    if rel.name == "__init__.py":
        return False
    if "__pycache__" in parts:
        return False
    if any(part.startswith(".") or part.startswith("_") for part in parts):
        return False
    if any(part in {"", ".", ".."} for part in parts):
        return False

    if parts[0] == "users":
        if len(parts) != 3:
            return False
        return parts[1].isdigit() and _is_safe_source_stem(Path(parts[2]).stem)

    return all(_is_safe_source_stem(part if i < len(parts) - 1 else Path(part).stem)
               for i, part in enumerate(parts))


def _is_safe_source_stem(stem: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]{0,49}", stem))
