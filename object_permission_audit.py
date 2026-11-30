"""Permission decision audit log.

One JSON line per permission check, appended to
``data/permissions/audit.jsonl``. The file is bounded the way object logs
are (object_logs.py, docs/runtime-contract.md "Log maintenance settings"):
when the active file reaches DBBASIC_PERMISSION_AUDIT_MAX_BYTES it is cut
into a numbered segment next to it, segments are gzip-compressed, and only
the newest DBBASIC_PERMISSION_AUDIT_KEEP_ROTATED are kept.

How a cut works, and why it loses nothing:

- Appends never wait for a cut. Each line is one O_APPEND write, made
  holding a SHARED flock on the open file itself (no second file to open;
  appenders never wait for one another).
- A cut is a rename of the active file, under an flock, by whichever
  writer first sees the file over the limit (re-checked under the lock, so
  several workers seeing it at once still cut once). A writer that opened
  the active file just before the rename writes into the renamed segment,
  which is the same inode. Nothing is copied at cut time.
- That is why the newest segment stays plain and is only compressed at the
  NEXT cut, a whole active file of appends later. Compression writes a
  temp file, renames it into place, then removes the plain segment; a
  crash in between leaves both forms, which readers count once (the plain
  one, which is the source) and the next cut cleans up.
- "A whole active file later" is usually long enough for a writer that
  opened the file before its rename, and it is not a guarantee: a worker
  descheduled between its open and its write (a busy box, more workers
  than cores, a slower free-threaded interpreter) can wake after the next
  cut copied the segment, and its line went into a file about to be
  unlinked, or already unlinked, and was lost. CI lost lines this way on
  3.14t. So the compressor holds an EXCLUSIVE flock on the segment from
  before its copy until after its unlink, and an appender, once it holds
  its shared lock, checks the file still has a link; if not, it reopens
  the active file and appends there.
- Segment names carry a sequence number before the timestamp, so they sort
  in the order they were cut even if the clock is set back.
- A cut that fails (disk full, permissions) is abandoned and the entry is
  still appended; the next append tries again.

Readers (GET /permissions/audit) read the active file and then segments,
newest first, until they have `limit` matching entries.
"""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from object_versions import DEFAULT_DATA_DIR

PERMISSIONS_DIR = "permissions"
AUDIT_FILE = "audit.jsonl"

AUDIT_MAX_BYTES_ENV = "DBBASIC_PERMISSION_AUDIT_MAX_BYTES"
AUDIT_KEEP_ROTATED_ENV = "DBBASIC_PERMISSION_AUDIT_KEEP_ROTATED"
DEFAULT_AUDIT_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_AUDIT_KEEP_ROTATED = 32

_SEGMENT_RE = re.compile(r"^audit-(\d{10})-\d{8}T\d{12}Z\.jsonl(\.gz)?$")


def audit_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the permission audit file path."""
    root = Path(base_dir) / PERMISSIONS_DIR
    path = root / AUDIT_FILE
    resolved_root = root.resolve(strict=False)
    resolved_path = path.resolve(strict=False)

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("Permission audit path escapes permissions directory") from exc

    return path


def append_permission_audit(
    entry: dict[str, Any],
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> Path:
    """Append one JSON-line permission audit entry, cutting the active file
    into a segment first when it has reached the size limit."""
    path = audit_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)

    max_bytes = _max_bytes()
    if max_bytes is not None and _size(path) >= max_bytes:
        try:
            _rotate(path, max_bytes=max_bytes, keep=_keep_rotated())
        except OSError:
            pass  # the entry below matters more than the cut; the next append retries

    line = json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n"
    for attempt in range(_APPEND_ATTEMPTS):
        with path.open("a", encoding="utf-8") as handle:
            # Shared lock on the file itself (no extra open), held until the
            # close below has flushed the line. A compressor holds it
            # exclusively from its copy to its unlink, so after taking it a
            # handle on a segment that has since been compressed sees no
            # links and starts again on the active file.
            _lock(handle, shared=True)
            if _unlinked(handle) and attempt + 1 < _APPEND_ATTEMPTS:
                continue
            handle.write(line)
            handle.flush()
            break

    return path


# A handle needs a second attempt only when its file was cut AND the next
# cut compressed it while this writer was between open and lock; a third
# needs that twice more over. The bound is only so a filesystem that
# reports no links for a live file can never spin an append forever.
_APPEND_ATTEMPTS = 8


def _lock(handle: Any, *, shared: bool) -> None:
    try:
        import fcntl
    except ImportError:  # pragma: no cover - not a POSIX host
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
    except OSError:
        # Where flock is emulated with fcntl locks (NFS), a shared lock on a
        # write-only handle is EBADF. Losing this lock only reopens the old,
        # rare race; failing would lose the entry, or the request, outright.
        pass


def _unlinked(handle: Any) -> bool:
    try:
        return os.fstat(handle.fileno()).st_nlink == 0
    except OSError:
        return False


def get_permission_audit(
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    limit: int = 100,
    action: str | None = None,
    object_id: str | None = None,
    collection: str | None = None,
    allowed: bool | None = None,
    enforced: bool | None = None,
) -> list[dict[str, Any]]:
    """Read recent permission audit entries (oldest first, at most `limit`),
    from the active file and, when that holds too few, the segments before
    it."""
    if limit < 1:
        raise ValueError("Permission audit limit must be at least 1")

    path = audit_path(base_dir)
    filters = {
        "action": action,
        "object_id": object_id,
        "collection": collection,
        "allowed": allowed,
        "enforced": enforced,
    }

    # The active file is opened BEFORE the segments are listed. A cut in
    # between turns the file this handle reads into the newest segment, so
    # that segment is recognised by inode and skipped: read once, not twice.
    # (Listing first would miss it instead.)
    active_inode = None
    try:
        handle = path.open(encoding="utf-8")
    except FileNotFoundError:
        newest: list[dict[str, Any]] = []
    else:
        with handle:
            active_inode = os.fstat(handle.fileno()).st_ino
            newest = _matching(handle, limit, filters)

    collected: deque[list[dict[str, Any]]] = deque([newest])
    count = len(newest)
    for segment in reversed(list_rotated_audit_files(base_dir)):
        if count >= limit:
            break
        entries = _read_segment(segment, limit, filters, skip_inode=active_inode)
        collected.appendleft(entries)
        count += len(entries)

    merged = [entry for entries in collected for entry in entries]
    return merged[-limit:]


def list_rotated_audit_files(base_dir: Path | str = DEFAULT_DATA_DIR) -> list[Path]:
    """The audit segments, oldest first, one path per segment.

    A segment present in both forms (a crash between writing the compressed
    copy and removing the plain one) is listed once, as the plain file: it
    is the source the compressed copy was made from.
    """
    root = audit_path(base_dir).parent
    try:
        names = os.listdir(root)
    except (FileNotFoundError, NotADirectoryError):
        return []
    chosen: dict[str, str] = {}
    for name in names:
        match = _SEGMENT_RE.match(name)
        if match is None or not (root / name).is_file():
            continue
        stem = name[: -len(".gz")] if match.group(2) else name
        if stem not in chosen or not match.group(2):
            chosen[stem] = name
    return [root / chosen[stem] for stem in sorted(chosen)]


def _max_bytes() -> int | None:
    """The active file's size limit; None means never cut."""
    value = _env_int(AUDIT_MAX_BYTES_ENV, DEFAULT_AUDIT_MAX_BYTES)
    return value if value > 0 else None


def _keep_rotated() -> int | None:
    """How many segments to keep; None means keep them all."""
    value = _env_int(AUDIT_KEEP_ROTATED_ENV, DEFAULT_AUDIT_KEEP_ROTATED)
    return value if value > 0 else None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _size(path: Path) -> int:
    try:
        return os.stat(path).st_size
    except OSError:
        return 0


def _rotate(path: Path, *, max_bytes: int, keep: int | None) -> None:
    with _rotation_lock(path):
        # Another worker may have cut it between our stat and the lock.
        if _size(path) < max_bytes:
            return
        root = path.parent
        segments = list_rotated_audit_files(root.parent)
        sequence = 1 + max((_sequence(segment) for segment in segments), default=0)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        cut = root / f"audit-{sequence:010d}-{stamp}.jsonl"
        os.replace(path, cut)

        # Every older plain segment is compressed now (the one just cut
        # waits for the next rotation; see the module docstring).
        for segment in segments:
            if not segment.name.endswith(".gz"):
                _compress(segment)

        if keep is not None:
            for stale in list_rotated_audit_files(root.parent)[:-keep]:
                for form in (stale, _gz_name(stale), _plain_name(stale)):
                    form.unlink(missing_ok=True)


def _compress(segment: Path) -> None:
    """Replace a plain segment with its gzip copy. The exclusive lock on the
    segment is held from before the copy until after the unlink: a writer
    still holding a handle on this inode either finishes its line before
    the copy starts, or finds the file unlinked once it gets the lock and
    appends to the active file instead (append_permission_audit)."""
    target = _gz_name(segment)
    temp = segment.with_name(f".{target.name}.tmp")
    with segment.open("rb") as source:
        _lock(source, shared=False)
        try:
            with gzip.open(temp, "wb", compresslevel=6) as sink:
                shutil.copyfileobj(source, sink)
            os.replace(temp, target)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        segment.unlink(missing_ok=True)


def _gz_name(segment: Path) -> Path:
    return segment if segment.name.endswith(".gz") else segment.with_name(segment.name + ".gz")


def _plain_name(segment: Path) -> Path:
    return segment.with_name(segment.name[: -len(".gz")]) if segment.name.endswith(".gz") else segment


def _sequence(segment: Path) -> int:
    match = _SEGMENT_RE.match(segment.name)
    return int(match.group(1)) if match else 0


@contextmanager
def _rotation_lock(path: Path) -> Iterator[None]:
    """An advisory flock around a cut, as object_logs takes around its own
    rotation. Only cuts take it; appends never wait for it."""
    lock_path = path.with_name(f".{path.name}.lock")
    with lock_path.open("a") as lock_file:
        try:
            import fcntl
        except ImportError:  # pragma: no cover - not a POSIX host
            fcntl = None
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _read_segment(
    segment: Path,
    limit: int,
    filters: dict[str, Any],
    *,
    skip_inode: int | None,
) -> list[dict[str, Any]]:
    """The newest `limit` matching entries of one segment. A plain segment
    compressed (and removed) since it was listed is read from its
    compressed copy; an unreadable segment contributes nothing."""
    for candidate in (segment, _gz_name(segment)):
        try:
            if candidate.name.endswith(".gz"):
                with gzip.open(candidate, "rt", encoding="utf-8") as handle:
                    return _matching(handle, limit, filters)
            with candidate.open(encoding="utf-8") as handle:
                if skip_inode is not None and os.fstat(handle.fileno()).st_ino == skip_inode:
                    return []
                return _matching(handle, limit, filters)
        except FileNotFoundError:
            continue
        except (OSError, EOFError, UnicodeDecodeError):
            return []
    return []


def _matching(lines: Any, limit: int, filters: dict[str, Any]) -> list[dict[str, Any]]:
    entries: deque[dict[str, Any]] = deque(maxlen=limit)
    for line in lines:
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if _matches_filters(entry, **filters):
            entries.append(entry)
    return list(entries)


def _matches_filters(
    entry: dict[str, Any],
    *,
    action: str | None,
    object_id: str | None,
    collection: str | None,
    allowed: bool | None,
    enforced: bool | None,
) -> bool:
    if action is not None and entry.get("action") != action:
        return False
    if object_id is not None and entry.get("object_id") != object_id:
        return False
    if collection is not None and entry.get("collection") != collection:
        return False
    if enforced is not None and entry.get("enforced") is not enforced:
        return False
    if allowed is not None:
        decision = entry.get("decision")
        if not isinstance(decision, dict) or decision.get("allowed") is not allowed:
            return False

    return True
