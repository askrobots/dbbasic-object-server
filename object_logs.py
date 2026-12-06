"""Object log storage.

The working prototype stores object logs in TSV files:

data/logs/{object_id}/log.tsv

Rows are written with a header. The default fields are ``entry_id``,
``timestamp``, ``level``, and ``message``; object code may add extra columns.
The active log stays plain TSV. Rotated logs are gzip-compressed by default.

Two readers, both in time order: read_object_logs (and get_object_logs,
its list-only form) pages from the oldest entry, rotated files oldest to
newest and then the active file; tail_object_logs pages from the newest.
Each opens only as many files as its page needs.
"""

from __future__ import annotations

import csv
import gzip
import io
import os
import re
import shutil
import sys
import time
import zlib
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import object_correlation
from object_namespace import validate_object_id
from object_versions import DEFAULT_DATA_DIR, InvalidObjectIdError


LOG_FILE = "log.tsv"
LOG_MAX_BYTES_ENV = "DBBASIC_LOG_MAX_BYTES"
LOG_COMPRESS_ROTATED_ENV = "DBBASIC_LOG_COMPRESS_ROTATED"
LOG_KEEP_ROTATED_ENV = "DBBASIC_LOG_KEEP_ROTATED"
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_KEEP_ROTATED = 32
FALSE_VALUES = {"0", "false", "no", "off"}
DEFAULT_LOG_FIELDS = [
    "entry_id",
    "correlation_id",
    "timestamp",
    "level",
    "message",
    "method",
    "status",
    "duration_ms",
    "error_type",
    "error",
]


class ObjectLogger:
    """Runtime logger injected into object modules as ``_logger``."""

    def __init__(
        self,
        object_id: str,
        base_dir: Path | str = DEFAULT_DATA_DIR,
        *,
        max_log_bytes: int | None = None,
        compress_rotated: bool | None = None,
        keep_rotated: int | None = None,
    ):
        self.object_id = object_id
        self.base_dir = Path(base_dir)
        self.max_log_bytes = max_log_bytes
        self.compress_rotated = compress_rotated
        self.keep_rotated = keep_rotated

    def log(self, level: str, message: str, **fields: Any) -> dict[str, Any]:
        """Append one object-owned log entry."""
        return append_object_log(
            self.object_id,
            str(level).upper(),
            str(message),
            base_dir=self.base_dir,
            max_log_bytes=self.max_log_bytes,
            compress_rotated=self.compress_rotated,
            keep_rotated=self.keep_rotated,
            **fields,
        )

    def debug(self, message: str, **fields: Any) -> dict[str, Any]:
        """Log a DEBUG message."""
        return self.log("DEBUG", message, **fields)

    def info(self, message: str, **fields: Any) -> dict[str, Any]:
        """Log an INFO message."""
        return self.log("INFO", message, **fields)

    def warning(self, message: str, **fields: Any) -> dict[str, Any]:
        """Log a WARNING message."""
        return self.log("WARNING", message, **fields)

    def error(self, message: str, **fields: Any) -> dict[str, Any]:
        """Log an ERROR message."""
        return self.log("ERROR", message, **fields)

    def critical(self, message: str, **fields: Any) -> dict[str, Any]:
        """Log a CRITICAL message."""
        return self.log("CRITICAL", message, **fields)

    def get_logs(
        self,
        *,
        level: str | Iterable[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        **filters: str,
    ) -> list[dict[str, Any]]:
        """Read logs for this object."""
        return get_object_logs(
            self.object_id,
            base_dir=self.base_dir,
            level=level,
            limit=limit,
            offset=offset,
            **filters,
        )


def append_object_log(
    object_id: str,
    level: str,
    message: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    max_log_bytes: int | None = None,
    compress_rotated: bool | None = None,
    keep_rotated: int | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Append one entry to ``data/logs/{object_id}/log.tsv``."""
    log_dir = object_log_dir(object_id, base_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    if fields.get("correlation_id") is None:
        fields["correlation_id"] = object_correlation.current_correlation_id()

    entry = {
        "entry_id": uuid4().hex[:16],
        "timestamp": _utc_timestamp(),
        "level": level,
        "message": message,
        **fields,
    }
    entry = {key: value for key, value in entry.items() if value is not None}

    _append_log_entry(
        log_dir / LOG_FILE,
        entry,
        max_log_bytes=max_log_bytes,
        compress_rotated=compress_rotated,
        keep_rotated=keep_rotated,
    )
    return entry


def get_object_logs(
    object_id: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    level: str | Iterable[str] | None = None,
    limit: int | None = None,
    offset: int = 0,
    **filters: str,
) -> list[dict[str, Any]]:
    """Return object logs from ``data/logs/{object_id}``, oldest first.

    The entries of read_object_logs; a damaged archive is skipped silently
    here, so callers that must say so use read_object_logs.
    """
    return read_object_logs(
        object_id, base_dir, level=level, limit=limit, offset=offset, **filters
    ).entries


@dataclass
class LogPage:
    """A page of an object's log in time order, oldest first.

    ``has_more`` says whether a newer matching entry follows the page (only
    known when a ``limit`` was given). ``unreadable_files`` names rotated
    files that could not be read and were skipped.
    """

    entries: list[dict[str, Any]] = field(default_factory=list)
    has_more: bool = False
    rotated_files_read: int = 0
    unreadable_files: list[str] = field(default_factory=list)


def read_object_logs(
    object_id: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    level: str | Iterable[str] | None = None,
    limit: int | None = None,
    offset: int = 0,
    **filters: str,
) -> LogPage:
    """Matching entries in time order: skip ``offset``, return up to ``limit``.

    Before this, the order was storage order -- log.tsv first, then the
    archives oldest to newest -- so once a log had rotated, ``limit=N``
    returned the oldest rows of the newest file, not the oldest rows; one
    damaged archive failed every read (and the metadata count); and a row a
    writer had not finished came back as an entry with null fields.

    Now the archives are read oldest to newest and then the active file,
    stopping once ``offset + limit`` (plus one, for ``has_more``) matching
    entries have been seen, so a first page opens only the oldest archive.
    The files are fixed by the same snapshot as tail_object_logs (under the
    writer's lock), the active file is split the same way (an unfinished
    last row is left out), and a damaged archive is skipped and named.
    An archive deleted by retention after the snapshot is skipped: its rows
    are gone, and the rest are still in order.
    """
    if offset < 0:
        raise ValueError("offset must be at least 0")
    if limit is not None and limit < 0:
        raise ValueError("limit must be at least 0")

    log_dir = object_log_dir(object_id, base_dir)
    result = LogPage()
    want = None if limit is None else offset + limit + 1
    seen = 0
    page: list[dict[str, Any]] = []

    matches = _entry_matcher(level, filters)

    active, active_size, rotated_newest_first, locked = _snapshot_log_files(log_dir)
    newest_archive = rotated_newest_first[0] if rotated_newest_first else None
    archive_ids: set[str] = set()
    try:
        sources: list[tuple[str, Any]] = [("rotated", path) for path in reversed(rotated_newest_first)]
        if active is not None:
            sources.append(("active", active))

        for kind, source in sources:
            if want is not None and seen >= want:
                break
            if kind == "active":
                found = _plain_all(source, active_size)
                if matches is not None:
                    found = [e for e in found if matches(e)]
                if archive_ids:
                    # Lock wait ran out: a rotation in progress may have
                    # copied these rows into the newest archive already.
                    found = [e for e in found if e.get("entry_id") not in archive_ids]
            else:
                try:
                    found = _read_rotated(source)
                    if matches is not None:
                        found = [e for e in found if matches(e)]
                except FileNotFoundError:
                    continue
                except (OSError, EOFError, zlib.error, csv.Error, UnicodeDecodeError):
                    result.unreadable_files.append(source.name)
                    continue
                finally:
                    result.rotated_files_read += 1
                if not locked and source == newest_archive:
                    archive_ids = {e["entry_id"] for e in found if e.get("entry_id")}
            for entry in found:
                if seen >= offset and (limit is None or len(page) < limit):
                    page.append(entry)
                seen += 1
                if want is not None and seen >= want:
                    break
    finally:
        if active is not None:
            active.close()

    result.entries = page
    result.has_more = limit is not None and seen > offset + limit
    return result


def _entry_matcher(level, filters: dict[str, str]):
    """The filters of _filter_entries as one test per entry."""
    levels = None if level is None else ({level} if isinstance(level, str) else set(level))
    pairs = list(filters.items())
    if levels is None and not pairs:
        return None

    def matches(entry: dict[str, Any]) -> bool:
        if levels is not None and entry.get("level") not in levels:
            return False
        return all(entry.get(key) == value for key, value in pairs)

    return matches


def _read_rotated(path: Path) -> list[dict[str, Any]]:
    """Every entry of one archive, oldest first."""
    if path.suffix == ".gz":
        with gzip.open(path, "rb") as f:
            data = f.read()
        return _plain_all(io.BytesIO(data), len(data))
    with path.open("rb") as f:
        return _plain_all(f, os.fstat(f.fileno()).st_size)


def _plain_all(f, size: int) -> list[dict[str, Any]]:
    """Every whole entry of an uncompressed log, oldest first.

    One forward parse when the end is clean: the last record end is found
    in the final block (quote parity from the end, as tail does) and
    everything before it is parsed at once. Anything that does not split
    cleanly goes the tail reader's careful way, which also handles a torn
    quoted row and a hand-edited file.
    """
    fieldnames, body_start = _read_header(f, size)
    if fieldnames is not None and size > body_start:
        start = max(body_start, size - _TAIL_FIRST_BLOCK)
        f.seek(start)
        suffix = f.read(size - start)
        last = _record_end(suffix, 0, last=True)
        if last is not None:
            f.seek(body_start)
            body = f.read(start + last + 1 - body_start)
            try:
                return _parse_segment(body, fieldnames)
            except _NotTailable:
                pass
    return _plain_newest_matching(f, size, sys.maxsize, lambda e: True)[::-1]


# --- Reading the newest entries ---------------------------------------------
#
# The oldest-first reader used to read every retained file, gzip included,
# on every call, in storage order (log.tsv first). For an object that had
# run tens of thousands of times no request could reach the newest entries
# (limit is capped at 1000 and the route never passed offset), and each poll
# decompressed the whole history. tail_object_logs reads newest-first and stops as soon as it has enough:
# the active file is read backwards in growing blocks, and a rotated file is
# opened only when the files newer than it did not hold enough entries.
#
# Records are CSV with quoting, so a message holding a newline spans several
# physical lines. Reading backwards, a newline ends a record only when the
# bytes after it hold an even number of quote characters (the writer's
# QUOTE_MINIMAL output doubles a literal quote, so the count of `"` before any
# point says whether that point is inside a quoted field). The parity is
# counted from a known record end -- the end of the snapshot -- never from
# the start of the file, which is what makes reading from the end possible.
#
# Every row the writer produces has exactly one value per header field, so a
# row that does not is either a hand-edited line or a block boundary placed
# wrongly (a torn write that ended inside a quoted field flips the parity).
# Either way the reader stops guessing and reads that one file whole with
# csv.DictReader, as the reader always did, so the answer is never worse
# than that; only slower, for that file. Both readers below use this split.

TAIL_MAX = 1000
_TAIL_FIRST_BLOCK = 64 * 1024
_HEADER_MAX_BYTES = 64 * 1024
_TAIL_LOCK_WAIT_SECONDS = 2.0
_RECORD_BYTES = re.compile(rb'["\r\n]')


@dataclass
class LogTail:
    """The newest entries of an object's log, and what a pager needs next.

    ``entries`` is oldest to newest (chronological, the way ``tail -n``
    prints), so a client appends a page below what it already shows.
    ``newest_entry_id``/``newest_timestamp`` describe the newest entry that
    matches the filters, whatever ``offset`` skipped: a poller compares the
    id to learn that something new was written. ``has_more`` says whether an
    older matching entry is still retained on disk. ``rotated_files_read``
    and ``unreadable_files`` say how much of the history was touched.
    """

    entries: list[dict[str, Any]] = field(default_factory=list)
    has_more: bool = False
    newest_entry_id: str | None = None
    newest_timestamp: str | None = None
    rotated_files_read: int = 0
    unreadable_files: list[str] = field(default_factory=list)


class _NotTailable(Exception):
    """This file cannot be split from the end with confidence."""


def tail_object_logs(
    object_id: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    *,
    tail: int,
    offset: int = 0,
    level: str | Iterable[str] | None = None,
    **filters: str,
) -> LogTail:
    """Return the newest ``tail`` matching entries, skipping the newest ``offset``.

    ``offset`` pages backwards: ``offset=0`` is the newest page,
    ``offset=tail`` the page before it. Filters (``level`` and exact field
    matches) apply before counting, as in get_object_logs, so a rare level
    can make the reader walk further back to fill a page.

    Which files are read is fixed once, under the writer's lock (see
    _snapshot_log_files), so a rotation during the read neither repeats nor
    drops entries -- when the lock is obtained. If the wait for it runs out
    (a rotation holding it longer than _TAIL_LOCK_WAIT_SECONDS), the read is
    best-effort: the rotation in progress may already have written its
    archive while log.tsv is still there, so the newest archive's rows whose
    entry_id the active file already gave are dropped. The match is by
    entry_id alone, and object code may set its own (append_object_log takes
    it as a field): rows without one may then appear twice, and distinct rows
    sharing one may appear once. read_object_logs does the same.

    The newest row is served only once it ends in a line break. A row a
    writer has not finished is left out; so is a complete last row with no
    line ending, which only a hand edit produces (read_object_logs leaves it
    out too).

    A rotated file that cannot be decompressed is skipped and
    named in ``unreadable_files`` rather than failing the request: before
    this, one damaged archive made every log read of the object an error.
    """
    if tail < 1:
        raise ValueError("tail must be at least 1")
    if offset < 0:
        raise ValueError("offset must be at least 0")

    log_dir = object_log_dir(object_id, base_dir)
    result = LogTail()
    want = offset + tail + 1  # one more than the page says whether older ones exist
    seen = 0
    page_newest_first: list[dict[str, Any]] = []

    matches = _entry_matcher(level, filters) or (lambda entry: True)

    active, active_size, rotated, locked = _snapshot_log_files(log_dir)
    active_ids: set[str] = set()
    try:
        sources: list[tuple[str, Any]] = []
        if active is not None:
            sources.append(("active", active))
        sources.extend(("rotated", path) for path in rotated)

        for kind, source in sources:
            if seen >= want:
                break
            if kind == "active":
                found = _plain_newest_matching(source, active_size, want - seen, matches)
                if not locked:
                    # Fewer than wanted, or no archive is read: so these are
                    # all of the active file's matching rows when it matters.
                    active_ids = {e["entry_id"] for e in found if e.get("entry_id")}
            else:
                first_archive = result.rotated_files_read == 0
                try:
                    # After a lock timeout the newest archive may repeat the
                    # active file's rows; they are dropped below, so ask for
                    # that many more or the page comes up short.
                    found = _rotated_newest_matching(
                        source, want - seen + (len(active_ids) if first_archive else 0), matches
                    )
                    if first_archive and active_ids:
                        found = [e for e in found if e.get("entry_id") not in active_ids]
                        found = found[: want - seen]
                except FileNotFoundError:
                    # Removed by retention after the snapshot; everything
                    # older went first, so the retained history ends here.
                    break
                except (OSError, EOFError, zlib.error, csv.Error, UnicodeDecodeError):
                    result.unreadable_files.append(source.name)
                    continue
                finally:
                    result.rotated_files_read += 1
            for entry in found:
                if seen == 0:
                    result.newest_entry_id = entry.get("entry_id")
                    result.newest_timestamp = entry.get("timestamp")
                if offset <= seen < offset + tail:
                    page_newest_first.append(entry)
                seen += 1
    finally:
        if active is not None:
            active.close()

    result.entries = page_newest_first[::-1]
    result.has_more = seen > offset + tail
    return result


def _snapshot_log_files(log_dir: Path):
    """Open the active log and list the rotated ones as one consistent view.

    Rotation runs inside the writer's exclusive lock (``_log_file_lock``):
    it moves or compresses log.tsv and then unlinks it. Taking the same lock
    shared while opening log.tsv and listing the rotated files means the view
    is either wholly before a rotation or wholly after it; without it, a
    rotation landing between the two steps either listed the active file's
    entries twice (as log.tsv and as the new archive) or dropped the archive.
    The size is read under the lock too, and an append also happens inside
    it, so the snapshot never ends in a half-written row from this writer.

    The lock is only waited on briefly (a rotation compresses at most one
    file), and never created: a reader must not need write access, and a
    directory without the lock file has never had a writer that rotates.
    Once released, the open file keeps its contents even if it is rotated
    away, and the files listed can only disappear oldest first.
    """
    active_path = log_dir / LOG_FILE
    lock_path = active_path.with_name(f".{active_path.name}.lock")
    with _shared_log_lock(lock_path) as locked:
        try:
            active = active_path.open("rb")
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            active = None
        active_size = os.fstat(active.fileno()).st_size if active is not None else 0
        rotated = _rotated_log_files(log_dir) if log_dir.is_dir() else []
    return active, active_size, rotated[::-1], locked


@contextmanager
def _shared_log_lock(lock_path: Path):
    try:
        import fcntl
    except ImportError:  # no flock: best effort, as the writer is
        yield False
        return
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        yield False
        return
    locked = False
    try:
        deadline = time.monotonic() + _TAIL_LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    # Read without it: a half-written row is still left
                    # out, but a rotation in progress may show its rows in
                    # both log.tsv and the new archive (see tail_object_logs).
                    break
                time.sleep(0.005)
        yield locked
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _rotated_newest_matching(path: Path, want: int, matches) -> list[dict[str, Any]]:
    if path.suffix == ".gz":
        # A gzip stream cannot be read backwards; it is opened only when the
        # newer files did not hold enough entries.
        found = []
        for entry in reversed(_read_log_file(path)):
            if matches(entry):
                found.append(entry)
                if len(found) >= want:
                    break
        return found
    with path.open("rb") as f:
        return _plain_newest_matching(f, os.fstat(f.fileno()).st_size, want, matches)


def _plain_newest_matching(f, size: int, want: int, matches) -> list[dict[str, Any]]:
    """Up to ``want`` matching entries of an uncompressed log, newest first.

    Tries the end of the file as a record end (quote state 0), then as the
    inside of a quoted field a torn write left open (state 1), and falls back
    to reading the file whole when neither splits it cleanly.
    """
    if size == 0:
        return []
    for quote_state_at_end in (0, 1):
        try:
            return _backward_matching(f, size, want, matches, quote_state_at_end)
        except _NotTailable:
            continue
    f.seek(0)
    data = f.read(size)
    text = io.TextIOWrapper(io.BytesIO(data), newline="")
    entries = [entry for entry in (_clean_entry(row) for row in csv.DictReader(text, delimiter="\t")) if entry]
    if entries and (not data.endswith((b"\n", b"\r")) or None in entries[-1].values()):
        # The last row is unfinished (no line break, or fewer fields than the
        # header): a writer is still on it. It used to come back with nulls.
        entries.pop()
    found = []
    for entry in reversed(entries):
        if matches(entry):
            found.append(entry)
            if len(found) >= want:
                break
    return found


def _backward_matching(f, size: int, want: int, matches, quote_state_at_end: int):
    fieldnames, body_start = _read_header(f, size)
    if fieldnames is None:
        raise _NotTailable
    found: list[dict[str, Any]] = []
    if size <= body_start:
        return found

    block = _TAIL_FIRST_BLOCK
    pos = size
    carry = b""
    end_known = False  # whether a record end has been found below the snapshot end
    while True:
        start = max(body_start, pos - block)
        f.seek(start)
        buf = f.read(pos - start) + carry
        pos = start
        if not end_known:
            # Drop what follows the last record end: a row a writer has
            # not finished (only possible when the lock was not held).
            last = _record_end(buf, quote_state_at_end, last=True)
            if last is None:
                if pos == body_start:
                    # No record end anywhere. Under state 0 that is one
                    # unfinished row only if it holds no quote; a quote may
                    # be an unfinished row's open quoted field, which flips
                    # every boundary, so let state 1 (or the whole-file
                    # read) decide rather than call the file empty.
                    if quote_state_at_end or b'"' in buf:
                        raise _NotTailable
                    return found  # nothing but an unfinished row
                carry = buf
                block *= 2
                continue
            buf = buf[: last + 1]
            end_known = True
        if pos == body_start:
            segment, carry = buf, b""
        else:
            first = _record_end(buf, 0)
            if first is None:  # one record longer than the block
                carry = buf
                block *= 2
                continue
            segment, carry = buf[first + 1 :], buf[: first + 1]
        for entry in reversed(_parse_segment(segment, fieldnames)):
            if matches(entry):
                found.append(entry)
                if len(found) >= want:
                    return found
        if pos == body_start:
            return found
        block = min(block * 2, 8 * 1024 * 1024)


def _record_end(buf: bytes, quote_state_at_end: int, *, last: bool = False) -> int | None:
    """Index of the first (or last) line break in ``buf`` that is outside quotes.

    ``quote_state_at_end`` is 1 when the end of ``buf`` is inside a quoted
    field. A ``\\r`` and a ``\\n`` both count, so ``\\r\\n`` (the writer's),
    ``\\n`` (a hand edit) and a lone ``\\r`` all end records; the empty line
    between a ``\\r`` and its ``\\n`` is skipped by the parser.
    """
    quotes_after = buf.count(b'"') + quote_state_at_end
    found = None
    for match in _RECORD_BYTES.finditer(buf):
        if buf[match.start()] == 0x22:
            quotes_after -= 1
        elif quotes_after % 2 == 0:
            if not last:
                return match.start()
            found = match.start()
    return found


def _read_header(f, size: int) -> tuple[list[str] | None, int]:
    f.seek(0)
    head = f.read(min(size, _HEADER_MAX_BYTES))
    newline = head.find(b"\n")
    if newline < 0 or b'"' in head[:newline]:
        return None, 0
    rows = list(csv.reader(io.TextIOWrapper(io.BytesIO(head[: newline + 1]), newline=""), delimiter="\t"))
    if len(rows) != 1 or not rows[0]:
        return None, 0
    return rows[0], newline + 1


def _parse_segment(segment: bytes, fieldnames: list[str]) -> list[dict[str, Any]]:
    """Whole records, oldest first, decoded the way the old reader decodes them."""
    text = io.TextIOWrapper(io.BytesIO(segment), newline="")
    try:
        rows = list(csv.reader(text, delimiter="\t", strict=True))
    except csv.Error as exc:
        raise _NotTailable from exc
    entries = []
    for row in rows:
        if not row:
            continue
        if len(row) != len(fieldnames):
            raise _NotTailable
        entries.append(dict(zip(fieldnames, row)))
    return entries


def object_log_dir(object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return a validated object log directory path."""
    if not validate_object_id(object_id):
        raise InvalidObjectIdError(f"Invalid object ID: {object_id}")

    logs_root = Path(base_dir) / "logs"
    log_dir = logs_root / object_id
    resolved_root = logs_root.resolve(strict=False)
    resolved_dir = log_dir.resolve(strict=False)

    try:
        resolved_dir.relative_to(resolved_root)
    except ValueError as exc:
        raise InvalidObjectIdError(f"Object ID escapes logs directory: {object_id}") from exc

    return log_dir


def _read_log_file(log_file: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    with _open_log_file(log_file) as f:
        reader = csv.DictReader(f, delimiter="\t")
        for row in reader:
            entry = _clean_entry(row)
            if entry:
                entries.append(entry)
    return entries


def _open_log_file(log_file: Path):
    if log_file.suffix == ".gz":
        return gzip.open(log_file, "rt", newline="")

    return log_file.open("r", newline="")


def _clean_entry(row: dict[str | None, Any]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key is not None}


def _append_log_entry(
    log_file: Path,
    entry: dict[str, Any],
    *,
    max_log_bytes: int | None = None,
    compress_rotated: bool | None = None,
    keep_rotated: int | None = None,
) -> None:
    with _log_file_lock(log_file):
        _rotate_if_needed(
            log_file,
            max_log_bytes=_resolve_max_log_bytes(max_log_bytes),
            compress_rotated=_resolve_compress_rotated(compress_rotated),
            keep_rotated=_resolve_keep_rotated(keep_rotated),
        )

        fieldnames = _append_fieldnames(log_file, entry)
        is_new_file = not log_file.exists() or log_file.stat().st_size == 0

        with log_file.open("a", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter="\t")
            if is_new_file:
                writer.writeheader()
            writer.writerow(entry)


@contextmanager
def _log_file_lock(log_file: Path):
    """Use a best-effort advisory lock for rotation and appends."""
    lock_path = log_file.with_name(f".{log_file.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)

    with lock_path.open("a") as lock_file:
        try:
            import fcntl
        except ImportError:
            fcntl = None

        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)

        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(lock_file, fcntl.LOCK_UN)


def _rotate_if_needed(
    log_file: Path,
    *,
    max_log_bytes: int | None,
    compress_rotated: bool,
    keep_rotated: int | None,
) -> None:
    if max_log_bytes is None or not log_file.exists():
        return

    if log_file.stat().st_size < max_log_bytes:
        return

    rotated_path = _next_rotated_log_path(log_file.parent, compress_rotated=compress_rotated)

    if compress_rotated:
        temp_path = rotated_path.with_name(f".{rotated_path.name}.tmp")
        with log_file.open("rb") as source, gzip.open(temp_path, "wb", compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        temp_path.replace(rotated_path)
        log_file.unlink()
        _cleanup_rotated_logs(log_file.parent, keep_rotated=keep_rotated)
        return

    log_file.replace(rotated_path)
    _cleanup_rotated_logs(log_file.parent, keep_rotated=keep_rotated)


def _next_rotated_log_path(log_dir: Path, *, compress_rotated: bool) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    suffix = ".tsv.gz" if compress_rotated else ".tsv"
    candidate = log_dir / f"log-{timestamp}{suffix}"
    index = 1

    while candidate.exists():
        candidate = log_dir / f"log-{timestamp}-{index}{suffix}"
        index += 1

    return candidate


def _resolve_max_log_bytes(value: int | None) -> int | None:
    if value is not None:
        return value if value > 0 else None

    raw_value = os.environ.get(LOG_MAX_BYTES_ENV)
    if raw_value is None:
        return DEFAULT_LOG_MAX_BYTES

    try:
        parsed = int(raw_value)
    except ValueError:
        return DEFAULT_LOG_MAX_BYTES

    return parsed if parsed > 0 else None


def _resolve_compress_rotated(value: bool | None) -> bool:
    if value is not None:
        return value

    raw_value = os.environ.get(LOG_COMPRESS_ROTATED_ENV)
    if raw_value is None:
        return True

    return raw_value.strip().lower() not in FALSE_VALUES


def _resolve_keep_rotated(value: int | None) -> int | None:
    if value is not None:
        return value if value > 0 else None

    raw_value = os.environ.get(LOG_KEEP_ROTATED_ENV)
    if raw_value is None:
        return DEFAULT_LOG_KEEP_ROTATED

    try:
        parsed = int(raw_value)
    except ValueError:
        return DEFAULT_LOG_KEEP_ROTATED

    return parsed if parsed > 0 else None


def _rotated_log_files(log_dir: Path) -> list[Path]:
    return sorted(
        path
        for pattern in ("log-*.tsv", "log-*.tsv.gz")
        for path in log_dir.glob(pattern)
        if path.is_file()
    )


def _cleanup_rotated_logs(log_dir: Path, *, keep_rotated: int | None) -> None:
    if keep_rotated is None:
        return

    rotated_files = _rotated_log_files(log_dir)
    stale_files = rotated_files[:-keep_rotated]
    for stale_file in stale_files:
        stale_file.unlink(missing_ok=True)


def _append_fieldnames(log_file: Path, entry: dict[str, Any]) -> list[str]:
    existing = _existing_fieldnames(log_file)
    fieldnames = _merged_fieldnames(existing, entry.keys())

    if existing and fieldnames != existing:
        _rewrite_log_file(log_file, fieldnames)

    return fieldnames


def _existing_fieldnames(log_file: Path) -> list[str]:
    if not log_file.exists() or log_file.stat().st_size == 0:
        return []

    with log_file.open("r", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        return list(reader.fieldnames or [])


def _merged_fieldnames(existing: list[str], entry_keys: Iterable[str]) -> list[str]:
    fieldnames: list[str] = []
    for field in [*existing, *DEFAULT_LOG_FIELDS, *entry_keys]:
        if field not in fieldnames:
            fieldnames.append(field)
    return fieldnames


def _rewrite_log_file(log_file: Path, fieldnames: list[str]) -> None:
    entries = _read_log_file(log_file)
    temp_path = log_file.with_name(f".{log_file.name}.tmp")

    with temp_path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter="\t")
        writer.writeheader()
        writer.writerows(entries)

    temp_path.replace(log_file)


def _filter_entries(
    entries: list[dict[str, Any]],
    *,
    level: str | Iterable[str] | None,
    filters: dict[str, str],
) -> list[dict[str, Any]]:
    if level is not None:
        levels = {level} if isinstance(level, str) else set(level)
        entries = [entry for entry in entries if entry.get("level") in levels]

    for key, value in filters.items():
        entries = [entry for entry in entries if entry.get(key) == value]

    return entries


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
