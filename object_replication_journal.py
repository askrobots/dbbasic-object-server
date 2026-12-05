"""The replication journal: one ordered, hash-chained log of every change to
a replicated collection (docs: the replication plan, section 2).

Off unless DBBASIC_ENABLE_REPLICATION is true. Off, nothing here touches the
disk: no ``data/replication/`` directory, no stat on a write, and the records
files are byte for byte what they were without this module.

On, the collections named in DBBASIC_REPLICATION_COLLECTIONS are journalled.
A write to one of them appends one entry here, inside the collection's
records file lock, after every gate has passed and immediately BEFORE the
data is written (journal first). Then the data is written. Then:

  * the data write raises: the row is read back under the same lock; if it
    is still the old row a compensating entry (before and after swapped,
    ``"compensates": seq``) is appended, so the journal again says what the
    file holds;
  * the process dies between the two: the next writer to that collection, in
    any process, finds the entry it has not seen settle (``newest_unsettled``)
    and re-applies it when the row still has the entry's ``before_rev``
    (``redo_tail``). A crash therefore converges instead of diverging.

Layout, under the data directory::

    replication/
      state.json        {"role","epoch","epoch_started_after_seq","format"}
      journal.lock      the cross-process lock (flock)
      journal/
        00000000000000000001.jsonl   the segment, named by its first seq

An entry is one canonical JSON line (sorted keys, ``(",", ":")``,
``ensure_ascii=False``)::

    {"seq":12,"epoch":1,"prev":"<sha256 of entry 11's line>","at":"...Z",
     "stream":"notes","kind":"record","body":{...}}

An entry's hash is the sha256 of its line's bytes without the newline. The
first entry's ``prev`` is "". ``seq`` has no gap; ``epoch`` never decreases.

LOCK ORDER (a trap; keep it): check locks, then a collection's records file
lock (object_records._records_file_lock), then the journal lock. NOTHING is
acquired while the journal lock is held: object_records refuses to take a
records or check lock on a thread that holds it (JournalLockOrderError), and
the journal lock is not re-entrant. A rollup's nested parent update takes
its own journal lock after the child's is released.

The tripwire: object_records' two writers call ``assert_covered(collection)``.
For a replicated collection it raises UnjournalledWriteError unless the
thread is inside ``recording`` (an entry was appended), ``physical_only``
(compaction: the rows do not change) or ``applying`` (a redo, or a replay).
A new write path that forgets the journal fails on its first write.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

try:  # pragma: no cover - POSIX everywhere this server runs
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

ENABLE_ENV = "DBBASIC_ENABLE_REPLICATION"
COLLECTIONS_ENV = "DBBASIC_REPLICATION_COLLECTIONS"
FSYNC_ENV = "DBBASIC_REPLICATION_FSYNC"

REPLICATION_DIR = "replication"
STATE_FILE = "state.json"
LOCK_FILE = "journal.lock"
JOURNAL_DIR = "journal"
SEGMENT_SUFFIX = ".jsonl"
STATE_FORMAT = 1

ROLE_PRIMARY = "primary"
ROLE_FOLLOWER = "follower"
ROLE_FENCED = "fenced"
VALID_ROLES = frozenset({ROLE_PRIMARY, ROLE_FOLLOWER, ROLE_FENCED})

KIND_RECORD = "record"
KIND_PRUNE = "prune"
KIND_DEVICE_TOKEN = "device_token"
KIND_EPOCH = "epoch"

DEVICE_TOKENS_STREAM = "@device_tokens"
EPOCH_STREAM = "@epoch"

PRUNE_CHUNK = 500
_TAIL_WINDOW = 64 * 1024
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


class ReplicationError(Exception):
    """Base class for journal errors."""


class NotPrimaryError(ReplicationError):
    """The box is not the primary (fenced or a follower): no write is taken."""


class JournalCorruptError(ReplicationError):
    """The journal or its state file does not say what it must. Writes to a
    replicated collection are refused until a person looks (fail closed)."""


class ReplayError(ReplicationError):
    """A replay found a gap, a broken chain or a row that does not match."""


class UnjournalledWriteError(RuntimeError):
    """A replicated collection's records file was about to be written by a
    path that appended no journal entry. A bug in the write path, never a
    user error: the write is refused."""


class JournalLockOrderError(RuntimeError):
    """A lock was about to be taken while this thread holds the journal lock
    (or the journal lock was taken twice). See the module docstring."""


# --- configuration -----------------------------------------------------------------


def enabled(env: dict[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(ENABLE_ENV, "")).strip().lower() in _TRUE_VALUES


_STREAMS_CACHE: tuple[str, frozenset[str]] = ("", frozenset())


def replicated_streams() -> frozenset[str]:
    """The streams named in DBBASIC_REPLICATION_COLLECTIONS (empty when off)."""
    global _STREAMS_CACHE
    if not enabled():
        return frozenset()
    raw = os.environ.get(COLLECTIONS_ENV, "")
    cached_raw, cached = _STREAMS_CACHE
    if raw == cached_raw:
        return cached
    streams = frozenset(part.strip() for part in raw.split(",") if part.strip())
    _STREAMS_CACHE = (raw, streams)
    return streams


def is_replicated(stream: str) -> bool:
    """True when writes to ``stream`` are journalled. Reads the environment
    only: with the feature off it costs one dict lookup and no stat."""
    if not enabled():
        return False
    return stream in replicated_streams()


def fsync_enabled() -> bool:
    return str(os.environ.get(FSYNC_ENV, "")).strip().lower() in _TRUE_VALUES


def replication_dir(base_dir: Path | str) -> Path:
    return Path(base_dir) / REPLICATION_DIR


def journal_dir(base_dir: Path | str) -> Path:
    return replication_dir(base_dir) / JOURNAL_DIR


# --- thread state: the lock flag and the tripwire's cover ---------------------------

_TLS = threading.local()
_ANY = object()


def holding_journal_lock() -> bool:
    return bool(getattr(_TLS, "holding", False))


def refuse_while_holding_journal_lock(what: str) -> None:
    """Called by every other lock in the write path before it is taken."""
    if getattr(_TLS, "holding", False):
        raise JournalLockOrderError(
            f"{what} was about to be taken while the journal lock is held; the order is "
            "check locks, records file lock, journal lock, and nothing is taken after it"
        )


def _cover_stack() -> list[Any]:
    stack = getattr(_TLS, "cover", None)
    if stack is None:
        stack = _TLS.cover = []
    return stack


@contextmanager
def _cover(token: Any) -> Iterator[None]:
    stack = _cover_stack()
    stack.append(token)
    try:
        yield
    finally:
        stack.pop()


def recording(stream: str):
    """The writes inside are the data half of an entry just appended."""
    return _cover(("record", stream))


def physical_only(stream: str | None = None):
    """The writes inside change how rows are stored, not which rows there
    are (compaction, the append-mode transitions): no entry."""
    return _cover(("physical", _ANY if stream is None else stream))


def applying(stream: str | None = None):
    """The writes inside apply entries already in a journal (a redo here,
    a replay into another directory)."""
    return _cover(("applying", _ANY if stream is None else stream))


def assert_covered(stream: str) -> None:
    """The tripwire. See the module docstring."""
    if not is_replicated(stream):
        return
    for _kind, covered in getattr(_TLS, "cover", None) or ():
        if covered is _ANY or covered == stream:
            return
    raise UnjournalledWriteError(
        f"A write to replicated collection {stream!r} reached the records file without a "
        "journal entry. Every write path must append one (object_replication_journal)."
    )


# --- the lock ------------------------------------------------------------------------


def _ensure_dir(path: Path) -> None:
    if not path.is_dir():
        path.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


@contextmanager
def _journal_lock(base_dir: Path | str) -> Iterator[None]:
    """The cross-process journal lock: flock on replication/journal.lock.
    Not re-entrant; nothing may be acquired while it is held."""
    if getattr(_TLS, "holding", False):
        raise JournalLockOrderError("the journal lock is not re-entrant")
    if fcntl is None:  # pragma: no cover
        raise ReplicationError("replication needs fcntl.flock (POSIX)")
    directory = replication_dir(base_dir)
    _ensure_dir(directory)
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _TLS.holding = True
        try:
            yield
        finally:
            _TLS.holding = False
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# --- encoding -------------------------------------------------------------------------


def encode_entry(entry: dict[str, Any]) -> bytes:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def line_hash(line: bytes) -> str:
    return hashlib.sha256(line).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _segment_name(first_seq: int) -> str:
    return f"{first_seq:020d}{SEGMENT_SUFFIX}"


def _segments(base_dir: Path | str) -> list[Path]:
    directory = journal_dir(base_dir)
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith(SEGMENT_SUFFIX)
                       and not name.startswith("."))
    except FileNotFoundError:
        return []
    return [directory / name for name in names]


# --- the per-process view of the journal ----------------------------------------------


class _View:
    """What this process knows about one journal. Only touched while the
    journal lock is held (flock serializes threads too: each acquisition
    opens its own file description), except ``settled``, whose entries are
    only ever raised."""

    def __init__(self) -> None:
        self.reset()
        self.state_sig: tuple[int, int, int] | None = None
        self.state: dict[str, Any] | None = None

    def reset(self) -> None:
        self.segment: Path | None = None
        self.ino = -1
        self.end = 0                 # committed bytes of the active segment
        self.seq = 0
        self.hash = ""
        self.epoch = 0
        self.tracked_from = 0        # offset from which every entry was seen
        self.newest: dict[str, dict[str, Any] | None] = {}
        self.settled: dict[str, int] = {}


_VIEWS: dict[str, _View] = {}
_VIEWS_LOCK = threading.Lock()


def _view(base_dir: Path | str) -> _View:
    key = str(replication_dir(base_dir).resolve(strict=False))
    view = _VIEWS.get(key)
    if view is None:
        with _VIEWS_LOCK:
            view = _VIEWS.setdefault(key, _View())
    return view


def _parse_line(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int):
        return None
    return entry


def _truncate(path: Path, size: int) -> None:
    with open(path, "rb+") as handle:
        handle.truncate(size)


def _sync(base_dir: Path | str, view: _View) -> None:
    """Bring ``view`` up to the journal's committed end. Journal lock held.

    A torn last line (no newline, or not JSON) is cut off: it was never
    committed (the data write comes after the append returns). Anything
    else that does not continue the chain is JournalCorruptError."""
    segments = _segments(base_dir)
    if not segments:
        if view.seq:
            raise JournalCorruptError("the journal's segment is gone but this process saw entries")
        view.reset()
        return
    active = segments[-1]
    try:
        st = os.stat(active)
    except FileNotFoundError:
        view.reset()
        return
    if view.segment == active and view.ino == st.st_ino and view.end == st.st_size:
        return
    if view.segment == active and view.ino == st.st_ino and st.st_size > view.end:
        with open(active, "rb") as handle:
            handle.seek(view.end)
            data = handle.read(st.st_size - view.end)
        _consume(active, view, data, view.end)
        return
    _cold(active, view, st)


def _consume(path: Path, view: _View, data: bytes, start: int) -> None:
    """Fold new committed lines starting at byte ``start`` into the view."""
    cut = data.rfind(b"\n") + 1
    lines = data[:cut].split(b"\n")[:-1] if cut else []
    offset = start
    for index, line in enumerate(lines):
        entry = _parse_line(line)
        if entry is None:
            if index == len(lines) - 1:
                _truncate(path, offset)
                view.end = offset
                return
            raise JournalCorruptError(f"journal line at byte {offset} of {path.name} is not an entry")
        if entry["seq"] != view.seq + 1 or entry.get("prev") != view.hash:
            raise JournalCorruptError(
                f"journal entry {entry['seq']} does not follow entry {view.seq} (gap or broken chain)"
            )
        view.seq = entry["seq"]
        view.hash = line_hash(line)
        view.epoch = int(entry.get("epoch") or 0)
        view.newest[str(entry.get("stream"))] = entry
        offset += len(line) + 1
    view.end = start + cut
    if cut < len(data):
        _truncate(path, view.end)


def _last_line(path: Path, size: int) -> tuple[bytes | None, int, int]:
    """(last newline-terminated line, its start offset, committed end) of
    the first ``size`` bytes; (None, 0, 0) when there is no newline."""
    with open(path, "rb") as handle:
        window = _TAIL_WINDOW
        while True:
            start = max(0, size - window)
            handle.seek(start)
            data = handle.read(size - start)
            cut = data.rfind(b"\n")
            if cut < 0:
                if start == 0:
                    return None, 0, 0
                window *= 2
                continue
            prev = data.rfind(b"\n", 0, cut)
            if prev < 0 and start > 0:
                window *= 2
                continue
            line_start = start + prev + 1
            return data[prev + 1:cut], line_start, start + cut + 1


def _cold(path: Path, view: _View, st: os.stat_result) -> None:
    """Find the head from the end of the segment (no per-stream knowledge
    yet: entries before this point are found by _scan_for_stream)."""
    view.reset()
    view.segment = path
    view.ino = st.st_ino
    while True:
        size = os.stat(path).st_size
        line, line_start, committed = _last_line(path, size)
        if committed < size:
            _truncate(path, committed)
        if line is None:
            break
        entry = _parse_line(line)
        if entry is None:
            # A last line that is not an entry was never committed.
            _truncate(path, line_start)
            continue
        view.seq = entry["seq"]
        view.hash = line_hash(line)
        view.epoch = int(entry.get("epoch") or 0)
        break
    view.end = committed if line is not None else 0
    view.tracked_from = view.end


def _iter_backward(path: Path, end: int) -> Iterator[tuple[bytes, dict[str, Any]]]:
    """Committed entries before byte ``end`` (a line end), newest first."""
    with open(path, "rb") as handle:
        pos = end
        carry = b""
        while pos > 0:
            start = max(0, pos - 1024 * 1024)
            handle.seek(start)
            buf = handle.read(pos - start) + carry
            pos = start
            parts = buf.split(b"\n")
            if pos > 0:
                carry, whole = parts[0], parts[1:]
            else:
                carry, whole = b"", parts
            for line in reversed(whole):
                if not line:
                    continue
                entry = _parse_line(line)
                if entry is None:
                    raise JournalCorruptError(f"journal line in {path.name} is not an entry")
                yield line, entry


# --- state.json ---------------------------------------------------------------------


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)


def _load_state(base_dir: Path | str, view: _View, *, create: bool) -> dict[str, Any] | None:
    """state.json, re-read when its stat signature changes. Journal lock held."""
    path = replication_dir(base_dir) / STATE_FILE
    sig = _stat_sig(path)
    if sig is not None and sig == view.state_sig and view.state is not None:
        return view.state
    if sig is None:
        if not create:
            return None
        if view.seq:
            raise JournalCorruptError(
                "replication/state.json is missing but the journal holds entries; "
                "restore the state file (its epoch must not go backwards)"
            )
        state = {"format": STATE_FORMAT, "role": ROLE_PRIMARY, "epoch": 1,
                 "epoch_started_after_seq": 0}
        _write_json_atomic(path, state)
        sig = _stat_sig(path)
    else:
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise JournalCorruptError(f"replication/state.json cannot be read: {exc}") from exc
    if (not isinstance(state, dict) or state.get("role") not in VALID_ROLES
            or not isinstance(state.get("epoch"), int) or state["epoch"] < 1
            or not isinstance(state.get("epoch_started_after_seq"), int)):
        raise JournalCorruptError("replication/state.json does not hold a role and an epoch")
    view.state_sig = sig
    view.state = state
    return state


def read_state(base_dir: Path | str) -> dict[str, Any] | None:
    """The state file as it is now, or None before the first entry."""
    view = _view(base_dir)
    with _journal_lock(base_dir):
        state = _load_state(base_dir, view, create=False)
        return dict(state) if state is not None else None


# --- appending -----------------------------------------------------------------------


def _write_lines(path: Path, payload: bytes, old_end: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                view = view[written:]
            if fsync_enabled():
                os.fsync(fd)
        except BaseException:
            # Leave no torn tail of our own behind when we can help it.
            try:
                os.ftruncate(fd, old_end)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)


def _append_locked(base_dir: Path | str, view: _View,
                   items: list[tuple[str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    _sync(base_dir, view)
    state = _load_state(base_dir, view, create=True)
    assert state is not None
    if state["role"] != ROLE_PRIMARY:
        raise NotPrimaryError(
            f"this box is {state['role']} (epoch {state['epoch']}); it takes no writes to "
            "replicated collections"
        )
    epoch = int(state["epoch"])
    if epoch < view.epoch:
        raise JournalCorruptError(
            f"replication/state.json says epoch {epoch} but the journal is at epoch {view.epoch}"
        )
    segment = view.segment
    if segment is None:
        _ensure_dir(journal_dir(base_dir))
        segment = journal_dir(base_dir) / _segment_name(view.seq + 1)
    seq, prev = view.seq, view.hash
    at = _utc_now()
    entries: list[dict[str, Any]] = []
    lines: list[bytes] = []
    for stream, kind, body in items:
        seq += 1
        entry = {"seq": seq, "epoch": epoch, "prev": prev, "at": at,
                 "stream": stream, "kind": kind, "body": body}
        line = encode_entry(entry)
        if b"\n" in line:  # pragma: no cover - json.dumps never emits one
            raise ReplicationError("an entry encoded to more than one line")
        entries.append(entry)
        lines.append(line)
        prev = line_hash(line)
    payload = b"".join(line + b"\n" for line in lines)
    _write_lines(segment, payload, view.end)
    st = os.stat(segment)
    if view.segment != segment:
        view.segment = segment
        view.ino = st.st_ino
        view.tracked_from = 0
    view.end += len(payload)
    if view.end != st.st_size:  # pragma: no cover - only we write under the lock
        view.reset()
    else:
        view.seq, view.hash, view.epoch = seq, prev, epoch
        for entry in entries:
            view.newest[entry["stream"]] = entry
    return entries


def append(base_dir: Path | str, items: Iterable[tuple[str, str, dict[str, Any]]]
           ) -> list[dict[str, Any]]:
    """Append entries ``(stream, kind, body)`` as one write; return them.

    Raises NotPrimaryError when state.json says the box is not the primary
    (the write is then refused before any data is touched)."""
    items = list(items)
    if not items:
        return []
    view = _view(base_dir)
    with _journal_lock(base_dir):
        return _append_locked(base_dir, view, items)


def head(base_dir: Path | str) -> dict[str, Any]:
    """{"seq","hash","epoch"} of the newest entry (0/""/0 when empty)."""
    view = _view(base_dir)
    with _journal_lock(base_dir):
        _sync(base_dir, view)
        return {"seq": view.seq, "hash": view.hash, "epoch": view.epoch}


def bump_epoch(base_dir: Path | str, reason: str) -> dict[str, Any]:
    """Start a new epoch (a restore replaced data behind the journal's back,
    or a promotion). state.json is written first, then the marker entry, so
    an entry's epoch never goes down. Returns the marker."""
    view = _view(base_dir)
    with _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=True)
        assert state is not None
        if state["role"] != ROLE_PRIMARY:
            raise NotPrimaryError(f"this box is {state['role']}; it does not start epochs")
        new_state = dict(state)
        new_state["epoch"] = int(state["epoch"]) + 1
        new_state["epoch_started_after_seq"] = view.seq
        new_state["epoch_reason"] = reason
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        view.settled.clear()
        marker = _append_locked(base_dir, view, [(EPOCH_STREAM, KIND_EPOCH, {
            "epoch": new_state["epoch"], "started_after_seq": view.seq, "reason": reason,
        })])
        return marker[0]


# --- settling: what a writer must check before it appends ----------------------------


def newest_unsettled(base_dir: Path | str, stream: str) -> dict[str, Any] | None:
    """The newest entry of ``stream`` in the current epoch, unless this
    process has already seen it settle. The caller holds the stream's
    records file lock, so no entry for it can appear meanwhile."""
    view = _view(base_dir)
    with _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or not view.seq:
            return None
        floor = int(state["epoch_started_after_seq"])
        if stream not in view.newest:
            view.newest[stream] = _scan_for_stream(view, stream, floor)
        entry = view.newest[stream]
        if entry is None or entry["seq"] <= floor:
            return None
        if entry["seq"] <= view.settled.get(stream, 0):
            return None
        return entry


def _scan_for_stream(view: _View, stream: str, floor: int) -> dict[str, Any] | None:
    if view.segment is None or view.tracked_from <= 0:
        return None
    needle = b'"stream":' + json.dumps(stream, ensure_ascii=False).encode("utf-8")
    for line, entry in _iter_backward(view.segment, view.tracked_from):
        if entry["seq"] <= floor:
            return None
        if needle in line and entry.get("stream") == stream:
            return entry
    return None


def entries_before(base_dir: Path | str, seq: int, count: int) -> list[dict[str, Any]]:
    """The ``count`` entries just before ``seq``, oldest first."""
    if count <= 0:
        return []
    view = _view(base_dir)
    found: list[dict[str, Any]] = []
    with _journal_lock(base_dir):
        _sync(base_dir, view)
        if view.segment is None:
            return []
        for _line, entry in _iter_backward(view.segment, view.end):
            if entry["seq"] >= seq:
                continue
            if entry["seq"] < seq - count:
                break
            found.append(entry)
    found.reverse()
    if len(found) != count:
        raise JournalCorruptError(f"entries {seq - count}..{seq - 1} are not in the journal")
    return found


def mark_settled(base_dir: Path | str, stream: str, seq: int) -> None:
    view = _view(base_dir)
    if seq > view.settled.get(stream, 0):
        view.settled[stream] = seq


def forget(base_dir: Path | str | None = None) -> None:
    """Drop this process's cached view (tests; a restore of the directory)."""
    if base_dir is None:
        _VIEWS.clear()
    else:
        _VIEWS.pop(str(replication_dir(base_dir).resolve(strict=False)), None)


def redo_tail(base_dir: Path | str, collection: str, *, roots: Iterable[Path] | None = None) -> str:
    """Settle ``collection``'s newest entry (see object_records). Returns
    "none", "current", "applied" or "diverged"."""
    import object_records  # a cycle at import time otherwise

    return object_records.journal_redo_tail(collection, base_dir=base_dir, roots=roots)


def redo_all(base_dir: Path | str, *, roots: Iterable[Path] | None = None) -> dict[str, str]:
    """redo_tail for every replicated collection that has a records file.
    Run at startup; never raises for one collection's sake."""
    results: dict[str, str] = {}
    if not enabled():
        return results
    for stream in sorted(replicated_streams()):
        if stream.startswith("@"):
            continue
        if not (Path(base_dir) / "collections" / stream).is_dir():
            continue
        try:
            results[stream] = redo_tail(base_dir, stream, roots=roots)
        except Exception as exc:  # noqa: BLE001 - reported, the server still starts
            results[stream] = f"error: {exc}"
    return results


# --- record bodies ---------------------------------------------------------------------


def row_rev(row: dict[str, Any] | None) -> str:
    """The journal's fingerprint of a stored row: sha256 of its canonical
    JSON with empty fields left out, "" for no row. Empty and absent are the
    same thing in a records file (a row is projected to the header, missing
    fields read as ""), so two files whose headers differ only by columns
    some rows never used hold equal rows under this rev."""
    if row is None:
        return ""
    payload = json.dumps({k: v for k, v in row.items() if v not in ("", None)},
                         sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_body(*, action: str, record_id: str, before: dict[str, str] | None,
                after: dict[str, str] | None, fields: list[str],
                change: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "action": action,
        "id": record_id,
        "before": before,
        "after": after,
        "before_rev": row_rev(before),
        "after_rev": row_rev(after),
        "fields": list(fields),
        "change": change,
    }


def compensating_body(body: dict[str, Any], seq: int) -> dict[str, Any]:
    """The entry that undoes ``body`` (before and after swapped)."""
    action = body.get("action")
    undo = {"create": "delete", "delete": "create"}.get(action, action)
    return {
        "action": undo,
        "id": body["id"],
        "before": body.get("after"),
        "after": body.get("before"),
        "before_rev": body.get("after_rev", ""),
        "after_rev": body.get("before_rev", ""),
        "fields": list(body.get("fields") or []),
        "change": None,
        "compensates": seq,
    }


# --- reading, replay and digests -----------------------------------------------------------


def read_entries(base_dir: Path | str) -> Iterator[tuple[bytes, dict[str, Any]]]:
    """Every committed entry, oldest first, with its line. Takes no lock: a
    line without its newline (a write in progress) is not yielded."""
    for segment in _segments(base_dir):
        with open(segment, "rb") as handle:
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return
                line = raw[:-1]
                entry = _parse_line(line)
                if entry is None:
                    raise JournalCorruptError(f"journal line in {segment.name} is not an entry")
                yield line, entry


def verify_chain(base_dir: Path | str) -> dict[str, Any]:
    """Check seq has no gap, every prev is the previous line's hash and the
    epoch never goes down. Returns {"count","head_seq","head_hash","epoch"};
    raises ReplayError on the first fault."""
    seq, prev, epoch, count = 0, "", 0, 0
    for line, entry in read_entries(base_dir):
        if count == 0:
            if entry["seq"] == 1 and entry.get("prev") != "":
                raise ReplayError("the first entry's prev is not empty")
        else:
            if entry["seq"] != seq + 1:
                raise ReplayError(f"seq gap: {seq} then {entry['seq']}")
            if entry.get("prev") != prev:
                raise ReplayError(f"entry {entry['seq']}: prev does not match entry {seq}")
            if int(entry.get("epoch") or 0) < epoch:
                raise ReplayError(f"entry {entry['seq']}: epoch went down")
        seq, prev, epoch = entry["seq"], line_hash(line), int(entry.get("epoch") or 0)
        count += 1
    return {"count": count, "head_seq": seq, "head_hash": prev, "epoch": epoch}


def replay_into(base_dir: Path | str, target_dir: Path | str, *,
                streams: Iterable[str] | None = None) -> dict[str, Any]:
    """Rebuild every journalled collection from the journal alone, into
    ``target_dir`` (an empty data directory), checking each entry's
    before_rev against the row the replay holds. The journal must begin
    with its collections empty. Raises ReplayError on any mismatch; a
    restore epoch marker cannot be replayed through and is an error.

    Returns {"entries", "collections": {name: rows}, "head_seq"}."""
    import object_records

    wanted = set(streams) if streams is not None else None
    tables: dict[str, tuple[list[str], dict[str, dict[str, str]]]] = {}
    chain = verify_chain(base_dir)

    def rev(row: dict[str, str] | None, fields: list[str]) -> str:
        return row_rev(row)

    count = 0
    for _line, entry in read_entries(base_dir):
        count += 1
        stream, kind, body = entry.get("stream"), entry.get("kind"), entry.get("body") or {}
        if kind == KIND_EPOCH:
            if body.get("reason") == "restore":
                raise ReplayError(f"entry {entry['seq']}: a restore replaced data; replay "
                                  "cannot cross it")
            continue
        if wanted is not None and stream not in wanted:
            continue
        if kind == KIND_RECORD:
            fields, rows = tables.setdefault(stream, (["id"], {}))
            current = rows.get(body["id"])
            # The row as the live file held it: projected to its header then.
            have = rev(current, fields)
            if have != body.get("before_rev", ""):
                raise ReplayError(
                    f"entry {entry['seq']} ({stream}/{body['id']}): the replayed row's rev "
                    f"does not match before_rev"
                )
            new_fields = list(body.get("fields") or fields)
            for name in fields:
                if name not in new_fields:
                    new_fields.append(name)
            tables[stream] = (new_fields, rows)
            if body.get("after") is None:
                rows.pop(body["id"], None)
            else:
                rows[body["id"]] = dict(body["after"])
        elif kind == KIND_PRUNE:
            fields, rows = tables.setdefault(stream, (["id"], {}))
            for record_id, before_rev in body.get("removed") or []:
                current = rows.get(record_id)
                if current is None or rev(current, list(body.get("fields") or fields)) != before_rev:
                    raise ReplayError(f"entry {entry['seq']}: pruned row {stream}/{record_id} "
                                      "does not match")
                rows.pop(record_id)
        else:
            raise ReplayError(f"entry {entry['seq']}: kind {kind!r} is not replayed yet")

    target = Path(target_dir)
    for stream, (fields, rows) in sorted(tables.items()):
        path = object_records.collection_records_file(stream, base_dir=target)
        with applying(stream):
            object_records._write_collection_records(
                stream, path, fields, [rows[key] for key in sorted(rows)])
    return {"entries": count, "head_seq": chain["head_seq"],
            "collections": {stream: len(rows) for stream, (_f, rows) in tables.items()}}


def collection_digest(base_dir: Path | str, collection: str) -> dict[str, Any]:
    """{"count","hash"} of a collection as stored: sha256 over
    ``id \\t rev \\n`` for every row sorted by id, rev being row_rev of the
    stored row. Equal digests mean equal rows, field for field."""
    import object_records

    path = object_records.collection_records_file(collection, base_dir=base_dir)
    if not path.exists():
        return {"count": 0, "hash": hashlib.sha256(b"").hexdigest()}
    fields, records, _index = object_records._cache_entry(collection, path)
    pairs = sorted(
        (str(row.get("id", "")),
         row_rev(row))
        for row in records
    )
    digest = hashlib.sha256()
    for record_id, rev in pairs:
        digest.update(f"{record_id}\t{rev}\n".encode("utf-8"))
    return {"count": len(pairs), "hash": digest.hexdigest()}
