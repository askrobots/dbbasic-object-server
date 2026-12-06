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
    any process (or the server's startup), finds the entry it has not seen
    settle (``newest_unsettled``) and, when the row still has the entry's
    ``before_rev``, appends the compensating entry (``settle_tail``).

Settling only ever UNDOES. A caller is told a write succeeded after its data
is written, so an entry whose data is missing was never acknowledged to
anyone: it is compensated, never applied. If the compensating append fails
too, the next settle tries again. An entry whose row holds its
``after_rev`` stands as it is.

Layout, under the data directory::

    replication/
      state.json        {"role","epoch","epoch_started_after_seq","format"}
      journal.lock      the cross-process lock (flock)
      journal/
        00000000000000000001.jsonl   a sealed segment, named by its first seq
        00000000000000004812.jsonl   the active segment (the newest)
        index.json                   a cache: each stream's newest entry in the
                                     sealed segments (rebuilt when missing)

Bounds: an append past DBBASIC_REPLICATION_SEGMENT_BYTES starts a new
segment (a batch never spans two). ``prune()`` deletes whole oldest segments
while the journal is over DBBASIC_REPLICATION_JOURNAL_MAX_BYTES, never the
active one, and never one a settle may still read: a replicated stream's
newest batch, and the batch a newest compensation undoes, stay (the pin).
A stream that pins is first settled under its own lock and given a
``settled`` checkpoint entry, so settling never looks behind it again.
``read_after`` serves a follower's cursor, or says the entries are "gone".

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
(compaction: the rows do not change) or ``applying`` (a replay into another
directory). Inside ``recording`` only ONE call to the writers is allowed: a
second raw write to the stream under the same entry is refused too. A new
write path that forgets the journal fails on its first write.

Durability: appends are flushed, not fsynced (DBBASIC_REPLICATION_FSYNC=true
fsyncs each one). Without fsync "journal first" holds against a killed
process, not against a power loss: the kernel may put the data on disk and
lose the entry. See docs/durability-and-recovery.md.

Standard library only.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

try:  # pragma: no cover - POSIX everywhere this server runs
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

ENABLE_ENV = "DBBASIC_ENABLE_REPLICATION"
COLLECTIONS_ENV = "DBBASIC_REPLICATION_COLLECTIONS"
FSYNC_ENV = "DBBASIC_REPLICATION_FSYNC"
SEGMENT_BYTES_ENV = "DBBASIC_REPLICATION_SEGMENT_BYTES"
MAX_BYTES_ENV = "DBBASIC_REPLICATION_JOURNAL_MAX_BYTES"
PRUNE_INTERVAL_ENV = "DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS"
DEFAULT_PRUNE_INTERVAL_SECONDS = 60
MAX_PRUNE_INTERVAL_SECONDS = 86400
DEFAULT_SEGMENT_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_BYTES = 256 * 1024 * 1024
MIN_BOUND_BYTES = 1024

REPLICATION_DIR = "replication"
STATE_FILE = "state.json"
LOCK_FILE = "journal.lock"
RESTORE_LOCK_FILE = "restore.lock"
JOURNAL_DIR = "journal"
INDEX_FILE = "index.json"
SEGMENT_SUFFIX = ".jsonl"
STATE_FORMAT = 1
INDEX_FORMAT = 1
MAX_READ_LIMIT = 1000

ROLE_PRIMARY = "primary"
ROLE_FOLLOWER = "follower"
ROLE_FENCED = "fenced"
VALID_ROLES = frozenset({ROLE_PRIMARY, ROLE_FOLLOWER, ROLE_FENCED})

KIND_RECORD = "record"
KIND_PRUNE = "prune"
KIND_DEVICE_TOKEN = "device_token"
KIND_EPOCH = "epoch"
# A checkpoint: every entry of ``stream`` up to body.through is settled (its
# data landed or was compensated). Written by prune() for a stream whose
# newest batch would otherwise pin an old segment; settling stops at it, so
# nothing older is ever read again. A follower applies nothing for it.
KIND_SETTLED = "settled"

DEVICE_TOKENS_STREAM = "@device_tokens"
EPOCH_STREAM = "@epoch"

PRUNE_CHUNK = 500
_TAIL_WINDOW = 64 * 1024
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})
_COLLECTION_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


class ReplicationError(Exception):
    """Base class for journal errors."""


# What a restore says on a box that is not the primary, from the HTTP route
# (package restore) and from the command line alike.
RESTORE_NOT_PRIMARY_MESSAGE = "This box is not the primary; restore on the primary"


class NotPrimaryError(ReplicationError):
    """The box is not the primary (fenced or a follower): no write is taken."""


class NewerPrimarySeenError(NotPrimaryError):
    """A configured peer answered that it is the primary of a higher epoch,
    but could not fence this box: no journalled write until a person fences
    it or confirms it is the primary (state.json ``newer_primary_seen``)."""

    def __init__(self, seen: Mapping[str, Any]) -> None:
        self.peer = str(seen.get("peer") or "")
        self.epoch = seen.get("epoch")
        super().__init__(
            f"{self.peer} answered that it is the primary of epoch {self.epoch}, above this "
            "box's: no write until this box is fenced (python -m object_replication fence) or "
            "a person confirms it is the primary (python -m object_replication confirm-primary "
            "--yes)")


class JournalCorruptError(ReplicationError):
    """The journal or its state file does not say what it must. Writes to a
    replicated collection are refused until a person looks (fail closed)."""


class JournalDivergedError(ReplicationError):
    """A stream's newest batch matches neither side of its file: it is not
    checkpointed (so prune keeps its segment) until a person mends it."""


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
#
# Every replication setting is read by ONE parser, settings(), so a value is
# judged the same way by the server, the daemon and the command-line tools,
# and a refusal always names the setting, the value given and what is
# allowed. It used to be read piece by piece: a byte count under 1024 was
# raised to 1024 without a word (and a later refusal then quoted 1024 to an
# operator who had typed 1000), a prune interval of "-5" or "soon" was
# accepted, and replication on with no collection named started and
# journalled nothing. A new setting is one line in settings(); a new
# "starts, but not as meant" check is one more entry in settings_warnings().


class ReplicationConfigError(ReplicationError, ValueError):
    """A replication setting is not valid, or two cannot work together."""


@dataclass(frozen=True)
class Settings:
    """The replication settings as parsed (settings())."""

    enabled: bool = False
    collections: frozenset[str] = frozenset()
    fsync: bool = False
    segment_bytes: int = DEFAULT_SEGMENT_BYTES
    max_bytes: int = DEFAULT_MAX_BYTES
    prune_interval_seconds: int = DEFAULT_PRUNE_INTERVAL_SECONDS


def _refused(name: str, raw: str, allowed: str) -> ReplicationConfigError:
    return ReplicationConfigError(f"{name}={raw} is not valid: {allowed}")


def _flag(source: Mapping[str, str], name: str) -> bool:
    raw = str(source.get(name, "")).strip()
    lowered = raw.lower()
    if lowered in _TRUE_VALUES:
        return True
    if lowered in _FALSE_VALUES:
        return False
    raise _refused(name, raw, "write true or false (also 1, 0, yes, no, on, off); "
                              "leaving it unset means false")


def _whole_number(source: Mapping[str, str], name: str, default: int, *,
                  minimum: int, maximum: int | None, unit: str) -> int:
    raw = str(source.get(name, "")).strip()
    if not raw:
        return default
    allowed = (f"give a whole number of {unit}, "
               + (f"at least {minimum}" if maximum is None else f"from {minimum} to {maximum}")
               + f" (default {default})")
    if not re.fullmatch(r"[+-]?[0-9]+", raw):
        raise _refused(name, raw, allowed)
    value = int(raw)
    if value < minimum or (maximum is not None and value > maximum):
        raise _refused(name, raw, allowed)
    return value


def _collections(source: Mapping[str, str]) -> frozenset[str]:
    raw = str(source.get(COLLECTIONS_ENV, ""))
    names = [part.strip() for part in raw.split(",") if part.strip()]
    for name in names:
        if name != DEVICE_TOKENS_STREAM and not _COLLECTION_NAME_RE.fullmatch(name):
            raise _refused(
                COLLECTIONS_ENV, raw.strip(),
                f"{name!r} is not a collection name; give collection names (letters, digits "
                f"and underscores, 1 to 64 characters) or {DEVICE_TOKENS_STREAM}, separated "
                "by commas")
    return frozenset(names)


def settings(env: Mapping[str, str] | None = None) -> Settings:
    """Every replication setting, parsed and checked, or ReplicationConfigError
    naming the setting, the value given and what is allowed.

    With replication off only DBBASIC_ENABLE_REPLICATION itself is judged
    (a misspelt "ture" must not read as off without a word); a box that
    does not replicate is not stopped over a setting it never reads.
    On: every value must parse and lie in its range, at least one
    collection must be named (on with none named journals nothing), and the
    journal bound must hold two segments (prune never deletes the one being
    written, so a smaller bound could never be met)."""
    source = os.environ if env is None else env
    if not _flag(source, ENABLE_ENV):
        return Settings()
    collections = _collections(source)
    if not collections:
        raise ReplicationConfigError(
            f"{ENABLE_ENV} is on but {COLLECTIONS_ENV} names no collection, so nothing would "
            f"be journalled; name the collections to replicate, separated by commas "
            f"(for example {COLLECTIONS_ENV}=orders,customers), or turn {ENABLE_ENV} off")
    segment = _whole_number(source, SEGMENT_BYTES_ENV, DEFAULT_SEGMENT_BYTES,
                            minimum=MIN_BOUND_BYTES, maximum=None, unit="bytes")
    bound = _whole_number(source, MAX_BYTES_ENV, DEFAULT_MAX_BYTES,
                          minimum=MIN_BOUND_BYTES, maximum=None, unit="bytes")
    if bound < 2 * segment:
        raise ReplicationConfigError(
            f"{MAX_BYTES_ENV}={bound} is smaller than twice {SEGMENT_BYTES_ENV}={segment}; "
            f"set it to at least {2 * segment}")
    return Settings(
        enabled=True, collections=collections, fsync=_flag(source, FSYNC_ENV),
        segment_bytes=segment, max_bytes=bound,
        prune_interval_seconds=_whole_number(
            source, PRUNE_INTERVAL_ENV, DEFAULT_PRUNE_INTERVAL_SECONDS,
            minimum=1, maximum=MAX_PRUNE_INTERVAL_SECONDS, unit="seconds"))


def settings_warnings(base_dir: Path | str, *, roots: Iterable[Path] | None = None,
                      env: Mapping[str, str] | None = None) -> list[str]:
    """What settings() cannot refuse because only time tells: a collection
    named in DBBASIC_REPLICATION_COLLECTIONS that does not exist (no schema,
    no records, no object). It may be created later, or it may be a typing
    mistake, and then the collection that was meant is not journalled at
    all. Computed when asked (the server and daemon at startup, and
    GET /admin/ops on every request), so it goes away once the collection
    exists. [] when replication is off or the settings are refused."""
    try:
        parsed = settings(env)
    except ReplicationConfigError:
        return []
    if not parsed.enabled:
        return []
    try:
        import object_collections

        existing = object_collections.existing_collection_names(base_dir=base_dir, roots=roots)
    except Exception:  # noqa: BLE001 - a report never takes its caller down
        return []
    out = []
    for name in sorted(parsed.collections - {DEVICE_TOKENS_STREAM} - existing):
        close = difflib.get_close_matches(name, sorted(existing), n=1, cutoff=0.6)
        out.append(
            f"{COLLECTIONS_ENV} names {name!r}, and no collection of that name exists (no "
            f"schema, no records, no object): nothing is journalled for it until one does. "
            "Check the spelling" + (f"; did you mean {close[0]!r}?" if close else "")
            + " A collection created later is journalled from its first write.")
    return out


def enabled(env: dict[str, str] | None = None) -> bool:
    """Whether replication is on. The write path asks this on every write,
    so it is one lookup and never raises; a value settings() would refuse
    reads as off here, and the server, the daemon and the tools refuse to
    start on it."""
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


def segment_bytes() -> int:
    """DBBASIC_REPLICATION_SEGMENT_BYTES: a segment past this size is sealed
    and the next append starts a new one (default 8 MiB, at least 1 KiB).
    The value as given: one settings() refuses raises here too."""
    return _whole_number(os.environ, SEGMENT_BYTES_ENV, DEFAULT_SEGMENT_BYTES,
                         minimum=MIN_BOUND_BYTES, maximum=None, unit="bytes")


def max_bytes() -> int:
    """DBBASIC_REPLICATION_JOURNAL_MAX_BYTES: prune() deletes whole oldest
    segments while the journal is bigger than this (default 256 MiB)."""
    return _whole_number(os.environ, MAX_BYTES_ENV, DEFAULT_MAX_BYTES,
                         minimum=MIN_BOUND_BYTES, maximum=None, unit="bytes")


def prune_interval_seconds() -> int:
    """DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS: the daemon prunes at most
    once in this many seconds (default 60, from 1 to 86400)."""
    return _whole_number(os.environ, PRUNE_INTERVAL_ENV, DEFAULT_PRUNE_INTERVAL_SECONDS,
                         minimum=1, maximum=MAX_PRUNE_INTERVAL_SECONDS, unit="seconds")


def check_bounds() -> None:
    """Refuse a journal bound smaller than two segments: prune would have
    nothing to keep but the one being written. Part of settings(), which
    the server, the daemon and the tools call at startup; prune() calls
    this alone (its caller's collection list may differ from the server's)."""
    segment, bound = segment_bytes(), max_bytes()
    if bound < 2 * segment:
        raise ReplicationConfigError(
            f"{MAX_BYTES_ENV}={bound} is smaller than twice {SEGMENT_BYTES_ENV}={segment}; "
            f"set it to at least {2 * segment}")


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


class _Budget:
    """How many writer calls a recording() may still make (one)."""

    def __init__(self, stream: str) -> None:
        self.stream = stream
        self.left = 1


def recording(stream: str):
    """The write inside is the data half of an entry just appended. One
    writer call only: a second one is a write with no entry of its own."""
    return _cover(("record", _Budget(stream)))


def physical_only(stream: str | None = None):
    """The writes inside change how rows are stored, not which rows there
    are (compaction, the append-mode transitions): no entry."""
    return _cover(("physical", _ANY if stream is None else stream))


def applying(stream: str | None = None):
    """The writes inside apply entries already in a journal (a replay into
    another directory)."""
    return _cover(("applying", _ANY if stream is None else stream))


def is_applying(stream: str) -> bool:
    """True inside ``applying(stream)`` (or ``applying()``) on this thread:
    the write is a follower storing what the primary already journalled
    (object_replication), the one write a follower takes."""
    for kind, covered in getattr(_TLS, "cover", None) or ():
        if kind == "applying" and (covered is _ANY or covered == stream):
            return True
    return False


def assert_covered(stream: str) -> None:
    """The tripwire. See the module docstring."""
    if not is_replicated(stream):
        return
    for _kind, covered in reversed(getattr(_TLS, "cover", None) or ()):
        if isinstance(covered, _Budget):
            if covered.stream != stream:
                continue
            if covered.left <= 0:
                raise UnjournalledWriteError(
                    f"A second write to replicated collection {stream!r} under one journal "
                    "entry: every write needs its own entry."
                )
            covered.left -= 1
            return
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


def _segment_first(path: Path) -> int:
    return int(path.name[: -len(SEGMENT_SUFFIX)])


def _segments(base_dir: Path | str) -> list[Path]:
    """The segments, oldest first. A segment is named by its first seq."""
    directory = journal_dir(base_dir)
    try:
        names = sorted(name for name in os.listdir(directory) if name.endswith(SEGMENT_SUFFIX)
                       and name[: -len(SEGMENT_SUFFIX)].isdigit())
    except FileNotFoundError:
        return []
    return [directory / name for name in names]


def _line_seq(line: bytes) -> int | None:
    """The seq of an entry line without parsing it. Keys are sorted and
    "seq" is the second last one at the top level; a string value cannot
    hold an unescaped quote, so the last '"seq":' is the top-level key."""
    at = line.rfind(b'"seq":')
    if at < 0:
        return None
    start = end = at + 6
    while end < len(line) and 48 <= line[end] <= 57:
        end += 1
    return int(line[start:end]) if end > start else None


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
        # state.json's "journal_id" as this process last read it: a rejoin
        # retires the journal and names a new id, so a process that saw the
        # old journal's entries knows they were moved on purpose (_sync).
        self.journal_id: str | None = None

    def reset(self) -> None:
        self.segment: Path | None = None   # the active segment
        self.ino = -1
        self.end = 0                 # committed bytes of the active segment
        self.seq = 0
        self.hash = ""
        self.epoch = 0
        self.seen_after = 0          # every entry above this seq was folded into newest
        self.newest: dict[str, dict[str, Any] | None] = {}
        self.settled: dict[str, int] = {}
        self.index: dict[str, Any] | None = None
        self.index_key: tuple[Any, ...] | None = None


_VIEWS: dict[str, _View] = {}
_VIEWS_LOCK = threading.Lock()


_VIEW_ALIASES: dict[str, _View] = {}


def _view(base_dir: Path | str) -> _View:
    """The view for a data directory: keyed by its resolved path, and
    remembered by the absolute spelling it was asked with, so the common
    call costs one dict lookup rather than a resolve() per write."""
    alias = str(base_dir)
    view = _VIEW_ALIASES.get(alias)
    if view is not None:
        return view
    key = str(replication_dir(base_dir).resolve(strict=False))
    with _VIEWS_LOCK:
        view = _VIEWS.setdefault(key, _View())
        if os.path.isabs(alias):  # a relative one depends on the working directory
            _VIEW_ALIASES[alias] = view
    return view


def _parse_line(line: bytes) -> dict[str, Any] | None:
    try:
        entry = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("seq"), int):
        return None
    return entry


def _parse_or_fail(line: bytes, path: Path) -> dict[str, Any]:
    entry = _parse_line(line)
    if entry is None:
        raise JournalCorruptError(f"journal line in {path.name} is not an entry")
    return entry


def _truncate(path: Path, size: int) -> None:
    with open(path, "rb+") as handle:
        handle.truncate(size)


def _sync(base_dir: Path | str, view: _View) -> None:
    """Bring ``view`` up to the journal's committed end. Journal lock held.

    Only a torn last line, one with no newline, is cut off: it was never
    committed (the append had not returned, so no data followed it). A line
    with its newline that is not an entry, or anything that does not
    continue the chain, is JournalCorruptError: replicated writes are
    refused until a person looks, and an ops event says so.

    The cost is bounded by the segment size: new bytes are read from where
    this process left off (through at most two rotations), and a cold view
    reads only the ends of the last two segments. Per-stream knowledge a
    cold view lacks comes from the active segment and the index of sealed
    segments (_scan_for_stream), never from the whole journal."""
    segments = _segments(base_dir)
    if not segments:
        if view.seq and _peek_journal_id(base_dir) == view.journal_id:
            raise JournalCorruptError("the journal's segments are gone but this process saw entries")
        # Empty, or retired by a rejoin (state.json names a new journal).
        view.reset()
        return
    active = segments[-1]
    try:
        st = os.stat(active)
    except FileNotFoundError:
        view.reset()
        return
    if view.segment == active and view.ino == st.st_ino:
        if view.end == st.st_size:
            return
        if st.st_size > view.end:
            _consume_from(active, view, view.end, st.st_size)
            return
    elif view.segment is not None and view.seq and view.segment in segments:
        at = segments.index(view.segment)
        try:
            same = os.stat(view.segment).st_ino == view.ino
        except FileNotFoundError:
            same = False
        if same and len(segments) - at <= 3:
            # Another process rotated: read on through the new segment(s).
            for number, segment in enumerate(segments[at:]):
                if number:
                    if _segment_first(segment) != view.seq + 1:
                        raise JournalCorruptError(
                            f"segment {segment.name} does not start after entry {view.seq}")
                    if _first_line(segment) is None:
                        # Its creator died before its first line was whole:
                        # nothing in it was committed, and it must not be
                        # taken for the segment holding the head.
                        if segment != segments[-1]:
                            raise JournalCorruptError(
                                f"segment {segment.name} is empty but is not the newest")
                        segment.unlink()
                        return
                    view.segment = segment
                    view.ino = os.stat(segment).st_ino
                    view.end = 0
                size = os.stat(segment).st_size
                if size > view.end:
                    _consume_from(segment, view, view.end, size)
            return
    _cold(segments, view)


def _consume_from(path: Path, view: _View, start: int, size: int) -> None:
    with open(path, "rb") as handle:
        handle.seek(start)
        data = handle.read(size - start)
    _consume(path, view, data, start)


def _consume(path: Path, view: _View, data: bytes, start: int) -> None:
    """Fold new committed lines starting at byte ``start`` into the view."""
    cut = data.rfind(b"\n") + 1
    lines = data[:cut].split(b"\n")[:-1] if cut else []
    offset = start
    for line in lines:
        entry = _parse_line(line)
        if entry is None:
            # It has its newline, so it was written whole: never cut it.
            raise JournalCorruptError(f"journal line at byte {offset} of {path.name} is not an entry")
        if entry["seq"] != view.seq + 1 or entry.get("prev") != view.hash:
            raise JournalCorruptError(
                f"journal entry {entry['seq']} does not follow entry {view.seq} (gap or broken chain)"
            )
        if offset == 0 and entry["seq"] != _segment_first(path):
            raise JournalCorruptError(f"segment {path.name} starts with entry {entry['seq']}")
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


def _first_line(path: Path) -> bytes | None:
    with open(path, "rb") as handle:
        raw = handle.readline()
    return raw[:-1] if raw.endswith(b"\n") else None


def _cold(segments: list[Path], view: _View) -> None:
    """Find the head from the end of the active segment (or, when a torn
    first line left it empty, of the one before, and the empty file goes).
    Per-stream knowledge comes later, from _scan_for_stream."""
    old_seq, settled = view.seq, view.settled
    view.reset()
    active = segments[-1]
    size = os.stat(active).st_size
    line, line_start, committed = _last_line(active, size)
    if committed < size:
        _truncate(active, committed)
    while line is None and len(segments) > 1:
        # An append that created this segment died before its line was
        # whole: nothing in it was committed. The head is in the one before.
        active.unlink()
        segments = segments[:-1]
        active = segments[-1]
        size = os.stat(active).st_size
        line, line_start, committed = _last_line(active, size)
        if committed < size:
            _truncate(active, committed)
    view.segment = active
    view.ino = os.stat(active).st_ino
    if line is None:
        if _segment_first(active) != 1:
            raise JournalCorruptError(f"segment {active.name} is empty and nothing precedes it")
        view.end = 0
    else:
        entry = _parse_line(line)
        if entry is None:
            raise JournalCorruptError(
                f"the last line of {active.name} (byte {line_start}) has its newline but is "
                "not an entry")
        view.seq = entry["seq"]
        view.hash = line_hash(line)
        view.epoch = int(entry.get("epoch") or 0)
        view.end = committed
        first = _first_line(active)
        first_entry = _parse_line(first) if first is not None else None
        if first_entry is None or first_entry["seq"] != _segment_first(active):
            raise JournalCorruptError(f"segment {active.name} does not start with its own seq")
        if len(segments) > 1:
            before = segments[-2]
            tail, _start, _end = _last_line(before, os.stat(before).st_size)
            if tail is None or _line_seq(tail) != first_entry["seq"] - 1 \
                    or line_hash(tail) != first_entry.get("prev"):
                raise JournalCorruptError(
                    f"segment {active.name} does not continue the chain of {before.name}")
    view.seen_after = view.seq
    if view.seq >= old_seq:
        view.settled = settled  # still the same journal, further on


def _iter_lines_backward(path: Path, end: int) -> Iterator[bytes]:
    """Committed lines before byte ``end`` (a line end), newest first."""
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
                if line:
                    yield line


def _iter_backward(path: Path, end: int) -> Iterator[tuple[bytes, dict[str, Any]]]:
    """Committed entries before byte ``end`` (a line end), newest first."""
    for line in _iter_lines_backward(path, end):
        yield line, _parse_or_fail(line, path)


def _segment_end(view: "_View | _Frozen", segment: Path) -> int:
    return view.end if segment == view.segment else os.stat(segment).st_size


# --- the index of sealed segments --------------------------------------------------------
#
# journal/index.json is a cache, rebuilt from the segments whenever it is
# missing, damaged or behind: {"format", "segments": {name: {"first","last",
# "last_hash","bytes"}}, "streams": {stream: {"seq","segment","offset"}}}.
# It covers the sealed segments (every one but the active), and "streams"
# holds each stream's newest entry among them, so a cold process finds any
# stream's newest entry by reading the active segment and one line.


def _empty_index() -> dict[str, Any]:
    return {"format": INDEX_FORMAT, "segments": {}, "streams": {}}


def _index_segment(index: dict[str, Any], path: Path) -> None:
    first = last = 0
    last_hash = ""
    offset = 0
    size = 0
    with open(path, "rb") as handle:
        for raw in handle:
            if not raw.endswith(b"\n"):
                raise JournalCorruptError(f"sealed segment {path.name} ends in a torn line")
            line = raw[:-1]
            entry = _parse_or_fail(line, path)
            seq = entry["seq"]
            first = first or seq
            last, last_hash = seq, line_hash(line)
            stream = str(entry.get("stream"))
            known = index["streams"].get(stream)
            if known is None or int(known.get("seq", 0)) < seq:
                index["streams"][stream] = {"seq": seq, "segment": path.name, "offset": offset}
            offset += len(raw)
            size = offset
    index["segments"][path.name] = {"first": first, "last": last, "last_hash": last_hash,
                                    "bytes": size}


def _load_index(base_dir: Path | str, view: _View, segments: list[Path]) -> dict[str, Any]:
    """The index, brought up to the sealed segments there are now. Journal
    lock held. Segments it has not seen are read once and added; pruned
    ones are dropped; one it describes wrongly makes it start again."""
    path = journal_dir(base_dir) / INDEX_FILE
    sealed = segments[:-1]
    key = (_stat_sig(path), tuple(p.name for p in sealed))
    if view.index is not None and view.index_key == key:
        return view.index
    index: dict[str, Any] | None = None
    if key[0] is not None:
        try:
            index = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            index = None
    if (not isinstance(index, dict) or index.get("format") != INDEX_FORMAT
            or not isinstance(index.get("segments"), dict)
            or not isinstance(index.get("streams"), dict)
            or index.get("checksum") != _index_checksum(index)):
        if key[0] is not None:
            _note_index_rebuild(base_dir, "index.json is damaged or was edited")
        index = _empty_index()
    index.pop("checksum", None)
    names = {p.name for p in sealed}
    active_name = segments[-1].name if segments else ""
    changed = False
    for name, info in list(index["segments"].items()):
        if name in names:
            try:
                size = os.stat(journal_dir(base_dir) / name).st_size
            except FileNotFoundError:
                size = -1
            if not isinstance(info, dict) or info.get("bytes") != size:
                index = _empty_index()
                changed = True
                break
        elif name >= active_name:
            index = _empty_index()  # it describes the active segment: start again
            changed = True
            break
        else:
            del index["segments"][name]  # pruned
            changed = True
    for segment in sealed:
        if segment.name not in index["segments"]:
            _index_segment(index, segment)
            changed = True
    if changed or key[0] is None:
        try:
            _write_json_atomic(path, {**index, "checksum": _index_checksum(index)})
        except OSError:
            pass  # a cache: the next load builds it again
    view.index = index
    view.index_key = (_stat_sig(path), key[1])
    return index


def _index_checksum(index: dict[str, Any]) -> str:
    """sha256 of the index's content: an edited or half-written index.json
    is rebuilt, never believed."""
    body = {name: index.get(name) for name in ("format", "segments", "streams")}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


def _rebuild_index(base_dir: Path | str, view: _View, segments: list[Path],
                   reason: str) -> dict[str, Any]:
    """Throw the index away and build it again from the segments. Journal
    lock held; the ops event is written after the lock is released."""
    _note_index_rebuild(base_dir, reason)
    try:
        (journal_dir(base_dir) / INDEX_FILE).unlink()
    except FileNotFoundError:
        pass
    view.index = None
    view.index_key = None
    return _load_index(base_dir, view, segments)


_PENDING_EVENTS: list[tuple[str, dict[str, Any]]] = []


def _note_index_rebuild(base_dir: Path | str, reason: str) -> None:
    import sys

    print(f"[dbbasic] replication: rebuilding the journal index ({reason})", file=sys.stderr,
          flush=True)
    _PENDING_EVENTS.append((str(base_dir), {"event": "journal_index_rebuilt", "reason": reason}))


def _flush_events() -> None:
    """Ops events noted under the journal lock, written once it is released
    (nothing is acquired while it is held)."""
    if holding_journal_lock():
        return
    while _PENDING_EVENTS:
        base_dir, details = _PENDING_EVENTS.pop(0)
        try:
            import object_ops_log

            object_ops_log.append_event(object_ops_log.REPLICATION, details, base_dir=base_dir)
        except Exception:  # noqa: BLE001 - the report is extra
            pass


def _read_entry_at(path: Path, offset: int, seq: int) -> dict[str, Any] | None:
    """The entry at ``offset`` of ``path``, or None when the segment is gone
    (pruned). A line there that is not entry ``seq`` is damage."""
    try:
        with open(path, "rb") as handle:
            handle.seek(offset)
            raw = handle.readline()
    except FileNotFoundError:
        return None
    entry = _parse_line(raw[:-1]) if raw.endswith(b"\n") else None
    if entry is None or entry["seq"] != seq:
        raise _IndexStale(f"the journal index points at no entry {seq} in {path.name}")
    return entry


class _IndexStale(Exception):
    """The index disagrees with the segments: rebuild it."""


# --- state.json ---------------------------------------------------------------------


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _peek_journal_id(base_dir: Path | str) -> str | None:
    """state.json's "journal_id" read directly (no view, no checks), for
    _sync's one question: was the journal retired on purpose?"""
    try:
        state = json.loads((replication_dir(base_dir) / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = state.get("journal_id") if isinstance(state, dict) else None
    return value if isinstance(value, str) else None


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
    if not _state_is_valid(state):
        raise JournalCorruptError("replication/state.json does not hold a role and an epoch")
    view.state_sig = sig
    view.state = state
    view.journal_id = state.get("journal_id") if isinstance(state.get("journal_id"), str) else None
    return state


def _state_is_valid(state: Any) -> bool:
    return (isinstance(state, dict) and state.get("role") in VALID_ROLES
            and isinstance(state.get("epoch"), int) and state["epoch"] >= 1
            and isinstance(state.get("epoch_started_after_seq"), int))


def peek_state(base_dir: Path | str) -> dict[str, Any] | None:
    """state.json as it is, read-only: no lock, no lock file made, nothing
    reported. None when there is no file. Raises JournalCorruptError when it
    cannot be read or does not hold a role and an epoch (the same test
    read_state applies). For a caller that must change nothing, such as the
    command-line restore's refusal."""
    path = replication_dir(base_dir) / STATE_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise JournalCorruptError(f"replication/state.json cannot be read: {exc}") from exc
    if not _state_is_valid(state):
        raise JournalCorruptError("replication/state.json does not hold a role and an epoch")
    return state


_REPORTED: set[tuple[str, str]] = set()


@contextmanager
def _reporting(base_dir: Path | str) -> Iterator[None]:
    """Around a journal-lock block: a JournalCorruptError is said once per
    process, on stderr and as an ops event, after the lock is released."""
    try:
        yield
        _flush_events()
    except JournalCorruptError as exc:
        _flush_events()
        key = (str(base_dir), str(exc))
        if key not in _REPORTED:
            _REPORTED.add(key)
            import sys

            print(f"[dbbasic] replication: the journal is damaged, writes to replicated "
                  f"collections are refused: {exc}", file=sys.stderr, flush=True)
            try:
                import object_ops_log

                object_ops_log.append_event(object_ops_log.REPLICATION,
                                            {"event": "journal_corrupt", "error": str(exc)},
                                            base_dir=base_dir)
            except Exception:  # noqa: BLE001 - the refusal is the point; the report is extra
                pass
        raise


def read_state(base_dir: Path | str) -> dict[str, Any] | None:
    """The state file as it is now, or None before the first entry."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        state = _load_state(base_dir, view, create=False)
        return dict(state) if state is not None else None


# --- appending -----------------------------------------------------------------------


def _write_lines(path: Path, payload: bytes, old_end: int, *, new: bool = False) -> None:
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
            # Leave no torn tail of our own behind when we can help it, and
            # no empty segment.
            try:
                if new:
                    os.unlink(path)
                else:
                    os.ftruncate(fd, old_end)
            except OSError:
                pass
            raise
    finally:
        os.close(fd)


def _write_segment_whole(path: Path, payload: bytes) -> None:
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(temp, path)  # never over an existing segment
    finally:
        os.unlink(temp)


def _append_locked(base_dir: Path | str, view: _View,
                   items: list[tuple[str, str, dict[str, Any]]]) -> list[dict[str, Any]]:
    _sync(base_dir, view)
    state = _load_state(base_dir, view, create=True)
    assert state is not None
    if state["role"] != ROLE_PRIMARY:
        fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
        if state["role"] == ROLE_FENCED and fenced_by.get("primary"):
            raise NotPrimaryError(
                f"this box is fenced: {fenced_by['primary']} is the primary since epoch "
                f"{fenced_by.get('epoch')}; write there")
        raise NotPrimaryError(
            f"this box is {state['role']} (epoch {state['epoch']}); it takes no writes to "
            "replicated collections"
        )
    _refuse_if_held(state)  # entries and markers alike
    if items and promotion_incomplete(state):
        # A promotion that stopped before its reaction cursors were set: no
        # write until `promote`, run again, finishes it (the marker alone,
        # with no items, may still be written).
        raise NotPrimaryError(
            "this box's promotion to primary did not finish; run promote again before it "
            "takes writes")
    epoch = int(state["epoch"])
    if epoch < view.epoch:
        raise JournalCorruptError(
            f"replication/state.json says epoch {epoch} but the journal is at epoch {view.epoch}"
        )
    started = int(state["epoch_started_after_seq"])
    base_seq, base_hash = view.seq, view.hash
    if view.segment is None and not view.seq and started > 0:
        # An empty journal on a promoted box: it continues the old primary's
        # numbering, after the last entry this box held, chained to that
        # entry's hash (start_promoted_epoch). Nothing else starts there.
        chain = state.get("epoch_chain")
        if not isinstance(chain, str) or not chain:
            raise JournalCorruptError(
                f"replication/state.json starts epoch {epoch} after seq {started} but names no "
                "chain, and the journal is empty")
        base_seq, base_hash = started, chain
    if epoch > max(view.epoch, 1):
        # state.json starts an epoch the journal has no marker for: bump_epoch
        # (or a promotion) writes the state first and the marker second, and
        # died between. Write the marker now, ahead of anything else.
        if base_seq != started:
            raise JournalCorruptError(
                f"replication/state.json starts epoch {epoch} after seq {started}, but the "
                f"journal's head is seq {view.seq} at epoch {view.epoch}"
            )
        items = [(EPOCH_STREAM, KIND_EPOCH, {
            "epoch": epoch, "started_after_seq": started,
            "reason": str(state.get("epoch_reason") or ""),
        })] + list(items)
    if not items:
        return []
    segment = view.segment
    sealed: Path | None = None
    if segment is None:
        _ensure_dir(journal_dir(base_dir))
        segment = journal_dir(base_dir) / _segment_name(base_seq + 1)
    elif view.seq and view.end >= segment_bytes():
        # Rotate: a batch never spans two segments, so a segment may run
        # past the bound by one batch.
        sealed = segment
        segment = journal_dir(base_dir) / _segment_name(view.seq + 1)
    new = segment != view.segment
    seq, prev = base_seq, base_hash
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
    if new and base_seq != view.seq:
        # The first segment of a promoted box's journal, named after a seq
        # above 1: written whole or not at all (a torn one could not be told
        # from a journal whose older segments are missing).
        _write_segment_whole(segment, payload)
    else:
        _write_lines(segment, payload, 0 if new else view.end, new=new)
    st = os.stat(segment)
    if new:
        view.segment = segment
        view.ino = st.st_ino
        view.end = 0
    view.end += len(payload)
    if view.end != st.st_size:  # pragma: no cover - only we write under the lock
        view.reset()
    else:
        view.seq, view.hash, view.epoch = seq, prev, epoch
        for entry in entries:
            view.newest[entry["stream"]] = entry
    if sealed is not None:
        try:
            _load_index(base_dir, view, _segments(base_dir))
        except (OSError, ReplicationError):
            pass  # a cache: the next reader builds it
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
    with _reporting(base_dir), _journal_lock(base_dir):
        written = _append_locked(base_dir, view, items)
    return written[len(written) - len(items):]


def head(base_dir: Path | str) -> dict[str, Any]:
    """{"seq","hash","epoch"} of the newest entry (0/""/0 when empty)."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        return {"seq": view.seq, "hash": view.hash, "epoch": view.epoch}


def bump_epoch(base_dir: Path | str, reason: str, *,
               restore_in_progress: bool | None = None) -> dict[str, Any]:
    """Start a new epoch (a restore replaced data behind the journal's back,
    or a promotion). state.json is written first, then the marker entry, so
    an entry's epoch never goes down; a marker lost between the two is
    written by the next append (_append_locked). ``restore_in_progress``
    sets or clears that flag in state.json (see finish_interrupted_restore).
    Returns the marker."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=True)
        assert state is not None
        if state["role"] != ROLE_PRIMARY:
            raise NotPrimaryError(f"this box is {state['role']}; it does not start epochs")
        _refuse_if_held(state)
        # A marker an earlier bump lost goes in first.
        _append_locked(base_dir, view, [])
        new_state = dict(state)
        new_state["epoch"] = int(state["epoch"]) + 1
        new_state["epoch_started_after_seq"] = view.seq
        new_state["epoch_reason"] = reason
        if restore_in_progress is not None:
            if restore_in_progress:
                new_state["restore_in_progress"] = True
            else:
                new_state.pop("restore_in_progress", None)
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        view.settled.clear()
        marker = _append_locked(base_dir, view, [])
        return marker[0]


def leave_to_primary(base_dir: Path | str) -> dict[str, Any]:
    """object_replication.leave_replication's write: state.json says
    primary, naming no primary and no fencing. The caller then starts a
    new epoch (bump_epoch). Only for a person leaving replication on
    purpose, never implicit."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None:
            raise ReplicationError("there is no replication state to leave")
        _refuse_if_held(state)
        new_state = {key: value for key, value in state.items()
                     if key not in ("primary", "fenced_by")}
        new_state.update(role=ROLE_PRIMARY, primary=None)
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


def adopt_follower_role(base_dir: Path | str, primary: str) -> dict[str, Any]:
    """Make state.json say this box follows ``primary`` (object_replication,
    a box configured with DBBASIC_FOLLOWER_OF), and return it.

    Only a box that has written nothing is changed: no state file yet, or a
    primary's state file with an empty journal. A box that holds entries
    keeps the role its state file names (a promoted box must not demote
    itself because its environment still says follower); the caller sees
    the role and refuses to pull. A follower that is pointed at another
    primary has the new URL recorded. From then on append() refuses every
    journalled write here (NotPrimaryError), the second line behind
    object_replication.refuse_follower_write."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is not None and state["role"] == ROLE_FOLLOWER:
            pinned = state.get("rejoined_to")
            if pinned:
                # rejoin named the primary: until the environment names the
                # same one, this box neither re-points nor pulls (the caller
                # sees primary != its setting and refuses).
                if pinned != primary:
                    return dict(state)
                new_state = {key: value for key, value in state.items()
                             if key != "rejoined_to"}
                new_state["primary"] = primary
            elif state.get("primary") == primary:
                return dict(state)
            else:
                new_state = {**state, "primary": primary}
        elif state is not None and (state["role"] != ROLE_PRIMARY or view.seq):
            return dict(state)
        else:
            new_state = {"format": STATE_FORMAT, "role": ROLE_FOLLOWER,
                         "epoch": int(state["epoch"]) if state else 1,
                         "epoch_started_after_seq": 0, "primary": primary}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


# --- promotion, fencing, rejoining (phase 6) ----------------------------------------
#
# state.json decides the role; these are the only writes that change it after
# a box has entries (object_replication runs them for a person: promote,
# fence, rejoin). Each is written state first, so a crash part way leaves a
# state that the same call, run again, finishes (or that refuses writes
# until it is). None of them deletes an entry.

PROMOTE_REASON = "promote"
PROMOTION_STEP_REACTIONS = "reactions"


def promotion_incomplete(state: Mapping[str, Any] | None) -> bool:
    """state.json is a primary whose promotion stopped before its reaction
    cursors were set: no reaction may run and no write may be taken until
    ``promote`` is run again (it resumes)."""
    promoted = state.get("promotion") if state else None
    return isinstance(promoted, dict) and promoted.get("step") != "done"


def start_promoted_epoch(base_dir: Path | str, *, epoch: int, after_seq: int, chain: str,
                         old_primary: str | None, at: str,
                         floors: Mapping[str, int] | None = None) -> dict[str, Any]:
    """A follower becomes the primary of ``epoch``. Its journal continues the
    old primary's numbering: the epoch marker is entry ``after_seq + 1`` and
    its ``prev`` is ``chain``, the hash of the last old-primary entry this
    box holds (its follower position). state.json is written first, then the
    marker; a crash between leaves a state the next append (or this call,
    run again with the same arguments) completes. The state carries
    ``promotion: {"step": "reactions"}`` until finish_promotion.

    ``floors`` are the followed collections whose snapshot (a reseed) holds
    entries past ``after_seq``: {collection: the seq it holds through}. They
    are kept as ``epoch_floors`` and shown in the status, so the old
    primary's set-aside leaves out what this box already holds.

    Refused (ReplicationError) unless state.json says follower and the
    journal is empty (a follower writes no entries of its own; a rejoined box
    had its old journal retired), or the epoch would not go up."""
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 2:
        raise ValueError("a promoted epoch is 2 or more")
    if isinstance(after_seq, bool) or not isinstance(after_seq, int) or after_seq < 0:
        raise ValueError("after_seq must be a seq")
    if not isinstance(chain, str) or (after_seq > 0 and not re.fullmatch(r"[0-9a-f]{64}", chain)):
        raise ValueError("chain must be the hash of entry after_seq")
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None:
            raise ReplicationError("this box has no replication state; only a follower is promoted")
        promoted = state.get("promotion")
        if (state["role"] == ROLE_PRIMARY and isinstance(promoted, dict)
                and int(state["epoch"]) == epoch
                and int(state["epoch_started_after_seq"]) == after_seq
                and state.get("epoch_chain", "") == chain):
            _append_locked(base_dir, view, [])  # the marker, if a crash lost it
            return dict(state)
        if state["role"] != ROLE_FOLLOWER:
            raise ReplicationError(f"this box is {state['role']}; only a follower is promoted")
        if view.seq or _segments(base_dir):
            raise ReplicationError(
                "this follower holds journal entries of its own; it cannot continue another "
                "primary's numbering")
        if epoch <= int(state["epoch"]):
            raise ReplicationError(f"epoch {epoch} is not above this box's epoch {state['epoch']}")
        new_state = {key: value for key, value in state.items()
                     if key not in ("fenced_by", "set_aside", "retire_journal")}
        new_state.update(
            role=ROLE_PRIMARY, primary=None, epoch=epoch, epoch_started_after_seq=after_seq,
            epoch_chain=chain, epoch_reason=PROMOTE_REASON,
            epoch_floors={str(k): int(v) for k, v in (floors or {}).items()},
            promotion={"step": PROMOTION_STEP_REACTIONS, "at": at, "old_primary": old_primary,
                       "after_seq": after_seq, "row_reactions": ROW_REACTIONS_HELD})
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        view.settled.clear()
        _append_locked(base_dir, view, [])
        return dict(new_state)


def finish_promotion(base_dir: Path | str) -> dict[str, Any]:
    """The last step of a promotion: the reaction cursors are set, so the
    box may take writes and run reactions. Idempotent."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or state["role"] != ROLE_PRIMARY:
            raise ReplicationError("this box is not a promoted primary")
        _append_locked(base_dir, view, [])  # the marker first, if it is missing
        promoted = state.get("promotion")
        if not isinstance(promoted, dict) or promoted.get("step") == "done":
            return dict(state)
        new_state = {**state, "promotion": {**promoted, "step": "done"}}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


ROW_REACTIONS_HELD = "held"
ROW_REACTIONS_RUNNING = "running"


def row_reactions_held(state: Mapping[str, Any] | None) -> bool:
    """A promoted box's mail, connector and timed-transition passes wait
    for a person (release_row_reactions): they act on a row's state, which
    may be behind the old primary's."""
    promoted = (state or {}).get("promotion")
    return isinstance(promoted, dict) and promoted.get("row_reactions") == ROW_REACTIONS_HELD


def release_row_reactions(base_dir: Path | str, at: str) -> dict[str, Any]:
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or state["role"] != ROLE_PRIMARY:
            raise ReplicationError("only a promoted primary holds its row reactions")
        promoted = state.get("promotion")
        if not row_reactions_held(state):
            return dict(state)
        new_state = {**state, "promotion": {**promoted, "row_reactions": ROW_REACTIONS_RUNNING,
                                            "row_reactions_released_at": at}}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


def fence_state(base_dir: Path | str, fenced_by: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    """A primary learns of a higher epoch: state.json says ``fenced`` (from
    this moment append() refuses every journalled write, and nothing here
    prunes or settles), naming who fenced it, with the set-aside still to
    copy (``set_aside: {"pending": true}``). Returns (state, changed).

    Already fenced: unchanged (the first fence's facts stand; a later,
    higher epoch is recorded as ``fenced_by_latest``). Refused
    (ReplicationError) for a follower, or when ``fenced_by["epoch"]`` is not
    above this box's epoch. Nothing is read or deleted from the journal."""
    by_epoch = fenced_by.get("epoch")
    if isinstance(by_epoch, bool) or not isinstance(by_epoch, int):
        raise ValueError("fenced_by needs the new epoch")
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=True)
        assert state is not None
        if state["role"] == ROLE_FENCED:
            known = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
            if by_epoch > int(known.get("epoch") or 0):
                new_state = {**state, "fenced_by_latest": dict(fenced_by)}
                _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
                view.state_sig = None
                return dict(new_state), False
            return dict(state), False
        if state["role"] != ROLE_PRIMARY:
            raise ReplicationError(f"this box is {state['role']}; only a primary is fenced")
        if by_epoch <= int(state["epoch"]):
            raise ReplicationError(
                f"epoch {by_epoch} is not above this box's epoch {state['epoch']}; "
                "a primary is fenced only by a higher epoch")
        new_state = {**state, "role": ROLE_FENCED, "fenced_by": dict(fenced_by),
                     "set_aside": {"pending": True}}
        new_state.pop("promotion", None)
        new_state.pop("newer_primary_seen", None)  # the fence is what it waited for
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state), True


def _refuse_if_held(state: Mapping[str, Any]) -> None:
    """While a newer primary's answer holds this box (newer_primary_seen),
    nothing may move its epoch or its replicated data: an entry, a marker,
    an epoch bump (a restore's, any caller's), leaving replication. Otherwise
    its epoch could pass the new primary's, whose probe would then fence
    itself. Every journal writer that can do either calls this under the
    journal lock."""
    seen = state.get("newer_primary_seen")
    if isinstance(seen, dict):
        raise NewerPrimarySeenError(seen)


def held_for_newer_primary(state: Mapping[str, Any] | None) -> bool:
    return bool(state) and isinstance(state.get("newer_primary_seen"), dict)


def hold_for_newer_primary(base_dir: Path | str, seen: Mapping[str, Any]) -> bool:
    """A primary hears from a configured peer that it is the primary of a
    higher epoch, and cannot be fenced by it: state.json records it
    (``newer_primary_seen``) and append() refuses every journalled write
    (NewerPrimarySeenError) until fence_state or clear_newer_primary. True
    when it was recorded now. Only on a primary, only for a higher epoch."""
    epoch = seen.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int):
        raise ValueError("a newer primary needs its epoch")
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=True)
        assert state is not None
        if state["role"] != ROLE_PRIMARY or epoch <= int(state["epoch"]):
            return False
        known = state.get("newer_primary_seen")
        if isinstance(known, dict) and int(known.get("epoch") or 0) >= epoch:
            return False
        new_state = {**state, "newer_primary_seen": dict(seen)}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return True


def clear_newer_primary(base_dir: Path | str) -> dict[str, Any] | None:
    """A person confirms this box is the primary: the hold is dropped.
    Returns what was recorded (None when nothing was)."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=True)
        assert state is not None
        seen = state.get("newer_primary_seen")
        if seen is None:
            return None
        new_state = dict(state)
        new_state.pop("newer_primary_seen", None)
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return seen if isinstance(seen, dict) else {}


def fenced_tail(base_dir: Path | str, after_seq: int) -> dict[str, Any]:
    """What a fenced box holds after ``after_seq`` (the seq the new primary
    started after): {"head_seq","oldest_seq","fork_hash","lines"}. ``lines``
    are the committed entry lines with seq > after_seq, oldest first, byte
    for byte; ``fork_hash`` the hash of entry ``after_seq`` (None when the
    journal no longer holds it, or never did). Only on a fenced box, whose
    journal no longer changes."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or state["role"] != ROLE_FENCED:
            raise ReplicationError("only a fenced box's tail is set aside")
        segments = _segments(base_dir)
        oldest = _segment_first(segments[0]) if segments else view.seq + 1
        head = view.seq
        fork = _hash_of(view, segments, after_seq) if after_seq <= head else None
        frozen = _Frozen(view.segment, view.end, view.seq, view.hash)
    lines = _lines_between(frozen, segments, max(after_seq + 1, oldest), head)
    return {"head_seq": head, "oldest_seq": oldest, "fork_hash": fork, "lines": lines}


def record_set_aside(base_dir: Path | str, summary: Mapping[str, Any]) -> dict[str, Any]:
    """Write the finished set-aside summary into a fenced box's state."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or state["role"] != ROLE_FENCED:
            raise ReplicationError("only a fenced box records a set-aside")
        new_state = {**state, "set_aside": dict(summary)}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


RETIRED_DIR = "retired"


def retire_to_follower(base_dir: Path | str, primary: str, journal_id: str,
                       at: str) -> dict[str, Any]:
    """Rejoin: a fenced box becomes a follower of ``primary``. state.json is
    written first (role follower, a new ``journal_id``, ``retire_journal``
    set), then the journal directory is MOVED to
    ``replication/retired/journal-epoch-<e>-<head>-<id>`` (never deleted: the
    set-aside is a copy of its tail, and the whole old history stays for a
    person), then the flag is cleared. A crash part way: the same call
    finishes it. Every other process learns from the new journal_id that the
    journal it saw was retired on purpose (_sync)."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None:
            raise ReplicationError("this box has no replication state")
        if not (state["role"] == ROLE_FENCED
                or (state["role"] == ROLE_FOLLOWER and state.get("retire_journal"))):
            raise ReplicationError(f"this box is {state['role']}; only a fenced box rejoins this way")
        if state["role"] == ROLE_FENCED:
            head = view.seq
            new_state = {key: value for key, value in state.items()
                         if key not in ("fenced_by", "fenced_by_latest", "set_aside",
                                        "epoch_chain", "promotion")}
            new_state.update(
                role=ROLE_FOLLOWER, primary=primary, rejoined_to=primary,
                epoch_started_after_seq=0, journal_id=journal_id,
                retire_journal=f"journal-epoch-{state['epoch']}-{head}-{journal_id[:12]}",
                rejoined={"at": at, "fenced_by": state.get("fenced_by"),
                          "set_aside": state.get("set_aside")})
            _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
            view.state_sig = None
            state = new_state
        source = journal_dir(base_dir)
        if source.exists():
            target = replication_dir(base_dir) / RETIRED_DIR / str(state["retire_journal"])
            _ensure_dir(target.parent)
            os.replace(source, target)
        view.reset()
        done = {key: value for key, value in state.items() if key != "retire_journal"}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, done)
        view.state_sig = None
        return dict(done)


def repoint_follower(base_dir: Path | str, primary: str) -> dict[str, Any]:
    """A follower is told to follow ``primary`` from now on (rejoin on a box
    that already follows). Only the URL changes."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or state["role"] != ROLE_FOLLOWER:
            raise ReplicationError("this box is not a follower")
        if state.get("primary") == primary and state.get("rejoined_to") == primary:
            return dict(state)
        new_state = {**state, "primary": primary, "rejoined_to": primary}
        _write_json_atomic(replication_dir(base_dir) / STATE_FILE, new_state)
        view.state_sig = None
        return dict(new_state)


def restore_flagged(base_dir: Path | str) -> bool:
    """state.json (as this process last read it) says a restore is under
    way or died part way. Cheap: no lock, no stat."""
    state = _view(base_dir).state
    return bool(state and state.get("restore_in_progress"))


@contextmanager
def restore_lock(base_dir: Path | str, *, blocking: bool = True) -> Iterator[bool]:
    """Held by a restore for its whole run, before any records lock (order:
    restore lock, records lock, journal lock). Yields False when not
    blocking and another process holds it."""
    if fcntl is None:  # pragma: no cover
        raise ReplicationError("replication needs fcntl.flock (POSIX)")
    directory = replication_dir(base_dir)
    _ensure_dir(directory)
    fd = os.open(directory / RESTORE_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def finish_interrupted_restore(base_dir: Path | str) -> bool:
    """A restore sets restore_in_progress (with its first epoch) and clears
    it (with its second). Found set while nobody holds the restore lock, the
    restore died part way: start the second epoch now, so a follower that
    read anything in between reseeds. True when it did."""
    with restore_lock(base_dir, blocking=False) as held:
        if not held:
            return False
        state = read_state(base_dir)
        if not state or not state.get("restore_in_progress"):
            return False
        bump_epoch(base_dir, "restore", restore_in_progress=False)
        return True


# --- settling: what a writer must check before it appends ----------------------------


def newest_unsettled(base_dir: Path | str, stream: str) -> dict[str, Any] | None:
    """The newest entry of ``stream`` in the current epoch, unless this
    process has already seen it settle or it is a checkpoint. The caller
    holds the stream's own lock (records file lock, or the token store's
    write lock), so no entry for it can appear meanwhile. A lost epoch
    marker is written first."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None:
            return None
        if int(state["epoch"]) > max(view.epoch, 1) and state["role"] == ROLE_PRIMARY:
            _append_locked(base_dir, view, [])
        if not view.seq:
            return None
        entry = _newest_for(base_dir, view, stream, int(state["epoch_started_after_seq"]))
        if entry is None or entry.get("kind") == KIND_SETTLED:
            return None
        if entry["seq"] <= view.settled.get(stream, 0):
            return None
        return entry


def _newest_for(base_dir: Path | str, view: _View, stream: str,
                floor: int) -> dict[str, Any] | None:
    """``stream``'s newest entry above ``floor``, or None. Journal lock
    held, view synced."""
    if stream not in view.newest:
        view.newest[stream] = _scan_for_stream(base_dir, view, stream)
    entry = view.newest[stream]
    if entry is None or entry["seq"] <= floor:
        return None
    return entry


def _scan_for_stream(base_dir: Path | str, view: _View, stream: str) -> dict[str, Any] | None:
    """The newest entry of ``stream`` this view has not folded in: the
    active segment is read back from its end (bounded by the segment size),
    then the index of sealed segments gives it in one line. None when there
    is none, or when it was in a segment that has been pruned."""
    if view.segment is None or view.seen_after <= 0:
        return None
    needle = b'"stream":' + json.dumps(stream, ensure_ascii=False).encode("utf-8")
    if _segment_first(view.segment) <= view.seen_after:
        for line in _iter_lines_backward(view.segment, view.end):
            seq = _line_seq(line)
            if seq is None:
                raise JournalCorruptError(f"journal line in {view.segment.name} is not an entry")
            if seq > view.seen_after or needle not in line:
                continue
            entry = _parse_or_fail(line, view.segment)
            if entry.get("stream") == stream:
                return entry
    segments = _segments(base_dir)
    index = _load_index(base_dir, view, segments)
    for attempt in range(2):
        info = index["streams"].get(stream)
        if info is None:
            return None  # no entry of it in the sealed segments (the checksum vouches)
        try:
            if not isinstance(info, dict):
                raise _IndexStale(f"the journal index entry for {stream} is damaged")
            try:
                seq, name, offset = int(info["seq"]), str(info["segment"]), int(info["offset"])
            except (KeyError, TypeError, ValueError):
                raise _IndexStale(f"the journal index entry for {stream} is damaged") from None
            entry = _read_entry_at(journal_dir(base_dir) / name, offset, seq)
            if entry is not None and entry.get("stream") != stream:
                raise _IndexStale(f"the journal index entry for {stream} names another stream")
            return entry
        except _IndexStale as exc:
            if attempt:
                raise JournalCorruptError(f"{exc}, even after rebuilding it") from None
            index = _rebuild_index(base_dir, view, segments, str(exc))
    return None  # pragma: no cover


def _lines_between(view: "_View | _Frozen", segments: list[Path], first: int,
                   last: int) -> list[bytes]:
    """The lines of entries ``first``..``last``, oldest first (the ones the
    journal no longer holds are absent). Journal lock held and view synced,
    or a _Frozen copy of one (read_after)."""
    found: list[bytes] = []
    if last < first:
        return found
    for segment in reversed(segments):
        start = _segment_first(segment)
        if start > last:
            continue
        for line in _iter_lines_backward(segment, _segment_end(view, segment)):
            seq = _line_seq(line)
            if seq is None:
                raise JournalCorruptError(f"journal line in {segment.name} is not an entry")
            if seq > last:
                continue
            if seq < first:
                break
            found.append(line)
        if start <= first:
            break
    found.reverse()
    return found


def entries_between(base_dir: Path | str, first: int, last: int) -> list[dict[str, Any]]:
    """Entries ``first``..``last`` (every stream, every segment), oldest
    first; the ones the journal does not hold are simply absent."""
    if last < first:
        return []
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        segments = _segments(base_dir)
        return [_parse_or_fail(line, Path("journal")) for line in
                _lines_between(view, segments, first, last)]


def batch_span(entry: dict[str, Any]) -> tuple[int, int]:
    """(first, last) seq of the batch ``entry`` was appended in. A batch is
    one write, so its seqs are contiguous; a torn one simply ends early."""
    part = (entry.get("body") or {}).get("part")
    seq = int(entry["seq"])
    if (isinstance(part, list) and len(part) == 2 and all(isinstance(x, int) for x in part)
            and 0 <= part[0] < part[1]):
        return seq - part[0], seq - part[0] + part[1] - 1
    return seq, seq


def batch_to_settle(base_dir: Path | str, stream: str, entry: dict[str, Any], *,
                    key: str = "id") -> tuple[list[dict[str, Any]], set[tuple[int, str]]]:
    """The entries settling ``entry`` must check: the batch it belongs to,
    or, when it is a compensation, the batch it compensates (so one cut
    short is finished). Also the (seq, row key) pairs already compensated
    since. Reads across segments; a compensated batch that the journal no
    longer holds is damage (prune never deletes one that may be unsettled)."""
    target = (entry.get("body") or {}).get("compensates")
    if isinstance(target, int):
        found = entries_between(base_dir, target, target)
        anchor = found[0] if found else None
        if anchor is None or anchor.get("stream") != stream:
            raise JournalCorruptError(
                f"journal entry {entry['seq']} compensates entry {target}, which is not "
                f"an entry of {stream} in this journal")
    else:
        anchor = entry
    first, last = batch_span(anchor)
    if anchor is entry and first == last:
        between = [dict(entry)]  # the common case: one entry, nothing to read
    else:
        between = entries_between(base_dir, first, int(entry["seq"]))
    original = [item for item in between
                if item.get("stream") == stream and first <= item["seq"] <= last]
    done: set[tuple[int, str]] = set()
    for item in between:
        body = item.get("body") or {}
        if item.get("stream") == stream and isinstance(body.get("compensates"), int):
            done.add((body["compensates"], str(body.get(key))))
    return original, done


def report_divergence(base_dir: Path | str, stream: str, entry: dict[str, Any],
                      row_key: str, local_rev: str) -> None:
    """The stored row matches neither side of a journalled change: nothing
    is written; an ops event and a line on stderr say so."""
    import sys

    body = entry.get("body") or {}
    details = {
        "event": "journal_divergence", "seq": entry.get("seq"), "stream": stream,
        "id": row_key, "entry_kind": entry.get("kind"),
        "expected_rev": body.get("before_rev") if entry.get("kind") != KIND_PRUNE else None,
        "after_rev": body.get("after_rev"), "local_rev": local_rev,
    }
    print(f"[dbbasic] replication: {stream}/{row_key} matches neither side of journal "
          f"entry {entry.get('seq')}; left as it is", file=sys.stderr, flush=True)
    try:
        import object_ops_log

        object_ops_log.append_event(object_ops_log.REPLICATION, details, base_dir=base_dir)
    except Exception:  # noqa: BLE001 - the report must not turn into a refused write
        pass


def mark_settled(base_dir: Path | str, stream: str, seq: int) -> None:
    view = _view(base_dir)
    if seq > view.settled.get(stream, 0):
        view.settled[stream] = seq


def forget(base_dir: Path | str | None = None) -> None:
    """Drop this process's cached view (tests; a restore of the directory)."""
    with _VIEWS_LOCK:
        if base_dir is None:
            _VIEWS.clear()
        else:
            _VIEWS.pop(str(replication_dir(base_dir).resolve(strict=False)), None)
        _VIEW_ALIASES.clear()


def finish_restore_if_flagged(base_dir: Path | str) -> bool:
    """Called by every settle: a restore that died part way left
    restore_in_progress set; finish its epoch now rather than at the next
    server start. Cheap when the flag is not set (no lock, no stat)."""
    if not restore_flagged(base_dir):
        return False
    return finish_interrupted_restore(base_dir)


def settle_tail(base_dir: Path | str, collection: str, *,
                roots: Iterable[Path] | None = None) -> str:
    """Settle ``collection``'s newest batch (see object_records): undo what
    never landed. Returns "off", "none", "current", "compensated" or
    "diverged". ``@device_tokens`` settles the token store."""
    if collection == DEVICE_TOKENS_STREAM:
        import object_device_tokens

        return object_device_tokens.journal_settle(base_dir=base_dir)
    import object_records  # a cycle at import time otherwise

    return object_records.journal_settle_tail(collection, base_dir=base_dir, roots=roots)


def settle_all(base_dir: Path | str, *, roots: Iterable[Path] | None = None) -> dict[str, str]:
    """settle_tail for every replicated collection that has a records
    directory (and the token store when it is named), after finishing a
    restore that died part way. Run at startup; never raises for one
    collection's sake."""
    results: dict[str, str] = {}
    if not enabled():
        return results
    if (replication_dir(base_dir) / STATE_FILE).exists():
        try:
            read_state(base_dir)
            if restore_flagged(base_dir) and finish_interrupted_restore(base_dir):
                results["@restore"] = "finished an interrupted restore's epoch"
        except Exception as exc:  # noqa: BLE001
            results["@restore"] = f"error: {exc}"
    for stream in sorted(replicated_streams()):
        if stream.startswith("@") and stream != DEVICE_TOKENS_STREAM:
            continue
        if stream != DEVICE_TOKENS_STREAM and not (Path(base_dir) / "collections" / stream).is_dir():
            continue
        try:
            results[stream] = settle_tail(base_dir, stream, roots=roots)
        except Exception as exc:  # noqa: BLE001 - reported, the server still starts
            results[stream] = f"error: {exc}"
    return results


def write_checkpoint(base_dir: Path | str, stream: str) -> dict[str, Any] | None:
    """Append a ``settled`` checkpoint for ``stream``. The caller holds the
    stream's own lock and has just settled it, so every entry of it so far
    is settled. Returns the checkpoint, or None when the newest entry is one
    already (or there is nothing above the epoch's start)."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        if state is None or not view.seq:
            return None
        entry = _newest_for(base_dir, view, stream, int(state["epoch_started_after_seq"]))
        if entry is None or entry.get("kind") == KIND_SETTLED:
            return None
        written = _append_locked(base_dir, view, [(stream, KIND_SETTLED,
                                                   {"through": int(entry["seq"])})])
        mark_settled(base_dir, stream, written[-1]["seq"])
        return written[-1]


def checkpoint_stream(base_dir: Path | str, stream: str, *,
                      roots: Iterable[Path] | None = None) -> dict[str, Any] | None:
    """Settle ``stream`` under its own lock, then write a checkpoint there.
    Works whether or not this process journals the stream (prune pins from
    the journal, not from the environment)."""
    if stream.startswith("@") and stream != DEVICE_TOKENS_STREAM:
        raise ReplicationError(f"{stream} is not a stream that can be settled")
    if stream == DEVICE_TOKENS_STREAM:
        import object_device_tokens

        return object_device_tokens.journal_checkpoint(base_dir=base_dir)
    import object_records

    return object_records.journal_checkpoint(stream, base_dir=base_dir, roots=roots)


# --- bounds, reading after a cursor, pruning -------------------------------------------


def bounds(base_dir: Path | str) -> dict[str, Any]:
    """{"oldest_seq","head_seq","head_hash","epoch","bytes","segments"}.
    ``oldest_seq`` is the first seq of the oldest segment (head_seq + 1
    when there is no entry). Entries oldest_seq..head_seq are readable."""
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        segments = _segments(base_dir)
        state = _load_state(base_dir, view, create=False)
        sizes = sum(os.stat(segment).st_size for segment in segments)
        return {
            "oldest_seq": _segment_first(segments[0]) if segments else view.seq + 1,
            "head_seq": view.seq, "head_hash": view.hash,
            "epoch": int(state["epoch"]) if state else max(view.epoch, 1),
            "bytes": sizes, "segments": len(segments),
        }


def oldest_seq(base_dir: Path | str) -> int:
    return int(bounds(base_dir)["oldest_seq"])


def head_seq(base_dir: Path | str) -> int:
    return int(bounds(base_dir)["head_seq"])


@dataclass(frozen=True)
class _Frozen:
    """Where a journal stood at one moment under the lock: what _hash_of and
    _lines_between read of a _View, for a scan made after the lock is let go."""

    segment: Path | None
    end: int
    seq: int
    hash: str


def _hash_of(view: "_View | _Frozen", segments: list[Path], seq: int) -> str | None:
    """The hash of entry ``seq``: "" for 0; for the entry just before the
    oldest kept one, that one's prev. None when the journal cannot say."""
    if seq == 0:
        return ""
    if seq == view.seq:
        return view.hash
    if not segments:
        return None
    oldest = _segment_first(segments[0])
    if seq == oldest - 1:
        first = _first_line(segments[0])
        entry = _parse_line(first) if first is not None else None
        return None if entry is None else str(entry.get("prev", ""))
    lines = _lines_between(view, segments, seq, seq)
    return line_hash(lines[0]) if lines else None


def read_after(base_dir: Path | str, after: int, epoch: int, chain: str, *,
               limit: int = 500, scope: Iterable[str] | None = None) -> dict[str, Any]:
    """The entries after a follower's cursor ``(epoch, after, chain)``.

    {"status": "ok", "epoch", "oldest_seq", "head_seq", "entries", "last_seq",
    "has_more"}: entries oldest first, at most ``limit`` seqs. With ``scope``
    (the streams a key may read), an entry outside it is replaced by a stub,
    and a run of them by one stub ``{"skip": [first, last], "hash": <hash of
    entry last>}``, so the chain stays checkable and nothing out of scope
    leaks but a count. Epoch markers are always in scope.

    Otherwise "status" is "gone" (another epoch, or ``after`` below
    oldest_seq - 1: the entries were pruned; reseed), "follower_ahead"
    (``after`` is past the head), "chain_mismatch" (entry ``after`` does not
    hash to ``chain``) or "not_primary". Each carries epoch, oldest_seq and
    head_seq. ValueError for a bad argument.

    The journal lock is held only to note where the journal stands (its
    head, its segments, the committed end of the active one): no entry is
    read under it. Every writer of every replicated collection waits on
    that lock, and a reader's cursor can sit megabytes behind the head, so
    reading under it let anyone with a key hold all writes up for the length
    of a scan. The scan is safe without it: a segment only grows by whole
    appended lines past the end that was noted, and a sealed one never
    changes. The one thing that can happen meanwhile is prune deleting a
    segment the scan wants, and then the entries are, truthfully, "gone"."""
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise ValueError("after must be a seq (0 or more)")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise ValueError("epoch must be 1 or more")
    if not isinstance(chain, str):
        raise ValueError("chain must be a hash")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_READ_LIMIT:
        raise ValueError(f"limit must be 1..{MAX_READ_LIMIT}")
    wanted = None if scope is None else frozenset(scope)
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        _sync(base_dir, view)
        state = _load_state(base_dir, view, create=False)
        current = int(state["epoch"]) if state else 1
        segments = _segments(base_dir)
        oldest = _segment_first(segments[0]) if segments else view.seq + 1
        base = {"epoch": current, "oldest_seq": oldest, "head_seq": view.seq}
        role = state["role"] if state else ROLE_PRIMARY
        if role != ROLE_PRIMARY:
            return {"status": "not_primary", "role": role, **base}
        if epoch != current or after < oldest - 1:
            return {"status": "gone", **base}
        if after > view.seq:
            return {"status": "follower_ahead", **base}
        # The journal as it stands now, for the unlocked scan below.
        frozen = _Frozen(view.segment, view.end, view.seq, view.hash)
    stop = min(frozen.seq, after + limit)
    try:
        with _reporting(base_dir):
            if _hash_of(frozen, segments, after) != chain:
                return {"status": "chain_mismatch", **base}
            lines = _lines_between(frozen, segments, after + 1, stop)
            if [_line_seq(line) for line in lines] != list(range(after + 1, stop + 1)):
                raise JournalCorruptError(
                    f"the journal does not hold entries {after + 1}..{stop}")
    except FileNotFoundError:
        # prune deleted a segment between the look and the scan.
        now = bounds(base_dir)
        return {"status": "gone", "epoch": now["epoch"], "oldest_seq": now["oldest_seq"],
                "head_seq": now["head_seq"]}
    items: list[dict[str, Any]] = []
    run: list[Any] | None = None
    for line in lines:
        entry = _parse_or_fail(line, Path("journal"))
        stream = entry.get("stream")
        if wanted is None or stream in wanted or stream == EPOCH_STREAM:
            if run is not None:
                items.append({"skip": [run[0], run[1]], "hash": run[2]})
                run = None
            items.append(entry)
        elif run is None:
            run = [entry["seq"], entry["seq"], line_hash(line)]
        else:
            run[1], run[2] = entry["seq"], line_hash(line)
    if run is not None:
        items.append({"skip": [run[0], run[1]], "hash": run[2]})
    return {"status": "ok", **base, "entries": items, "last_seq": stop,
            "has_more": stop < base["head_seq"]}


def _prune_plan(base_dir: Path | str, view: _View) -> dict[str, Any]:
    """What prune may delete now. Journal lock held.

    The bound asks for the oldest segments while the total is over
    max_bytes() (never the active one). A replicated stream whose newest
    entry (above the epoch's start) is not a checkpoint may still be
    settled by a writer, which reads its batch and, for a compensation, the
    batch it compensates: everything from the first seq of those must stay.
    That is the pin; only segments wholly below every pin go."""
    _sync(base_dir, view)
    state = _load_state(base_dir, view, create=False)
    if state is None:
        return {"status": "empty", "delete": [], "blocked_by": []}
    if state["role"] != ROLE_PRIMARY:
        return {"status": "not_primary", "delete": [], "blocked_by": []}
    segments = _segments(base_dir)
    sizes = [os.stat(segment).st_size for segment in segments]
    total = sum(sizes)
    # The segment holding the head (and so the chain's anchor for the next
    # append) and every one after it are never deleted. That is the active
    # segment, unless the newest file is an empty one a dying rotation left.
    keep_from = len(segments) - 1
    while keep_from > 0 and _segment_first(segments[keep_from]) > view.seq:
        keep_from -= 1
    want: list[int] = []
    left = total
    for number in range(keep_from):
        if left <= max_bytes():
            break
        want.append(number)
        left -= sizes[number]
    floor = int(state["epoch_started_after_seq"])
    pins: dict[str, int] = {}
    if want:
        # Every stream the journal holds, whatever this process's
        # DBBASIC_REPLICATION_COLLECTIONS says (the daemon's may differ from
        # the server's that wrote them).
        for stream in sorted(_journal_streams(base_dir, view, segments)):
            entry = _newest_for(base_dir, view, stream, floor)
            if entry is None or entry.get("kind") == KIND_SETTLED:
                continue
            pin = batch_span(entry)[0]
            target = (entry.get("body") or {}).get("compensates")
            if isinstance(target, int):
                pin = min(pin, target)
                lines = _lines_between(view, segments, target, target)
                if lines:
                    pin = min(pin, batch_span(_parse_or_fail(lines[0], Path("journal")))[0])
            pins[stream] = pin
    lowest = min(pins.values(), default=None)
    delete: list[Path] = []
    for number in want:
        last = _segment_first(segments[number + 1]) - 1
        if lowest is not None and last >= lowest:
            break
        delete.append(segments[number])
    blocked_by: list[str] = []
    if want and len(delete) < len(want):
        last_wanted = _segment_first(segments[want[-1] + 1]) - 1
        blocked_by = sorted(stream for stream, pin in pins.items() if pin <= last_wanted)
    return {"status": "ok", "delete": delete, "blocked_by": blocked_by, "bytes": total,
            "pins": pins}


def _journal_streams(base_dir: Path | str, view: _View, segments: list[Path]) -> set[str]:
    """The streams with an entry in the journal: the index's (sealed
    segments) and the active segment's. Epoch markers are not a stream
    anything settles. Journal lock held."""
    streams = set(_load_index(base_dir, view, segments)["streams"])
    if view.segment is not None:
        for line in _iter_lines_backward(view.segment, view.end):
            at = line.rfind(b'"stream":')
            if at < 0:
                raise JournalCorruptError(f"journal line in {view.segment.name} is not an entry")
            try:
                streams.add(json.loads(line[at + 9:-1].decode("utf-8")))
            except (UnicodeDecodeError, ValueError):
                streams.add(str(_parse_or_fail(line, view.segment).get("stream")))
    streams.discard(EPOCH_STREAM)
    return streams


def prune(base_dir: Path | str, *, roots: Iterable[Path] | None = None) -> dict[str, Any]:
    """Delete whole oldest segments while the journal is bigger than
    DBBASIC_REPLICATION_JOURNAL_MAX_BYTES; never the active segment, never
    one a writer's settle may still read (see _prune_plan). A stream that
    pins a segment the bound wants gone is first settled under its own lock
    and given a checkpoint, so a stream nobody writes any more does not
    hold the journal open for ever. Primary only. Returns {"status",
    "deleted", "checkpointed", "pinned_by", "bytes_before", "bytes_after",
    "oldest_seq"}."""
    if not enabled():
        return {"status": "off"}
    check_bounds()
    view = _view(base_dir)
    with _reporting(base_dir), _journal_lock(base_dir):
        plan = _prune_plan(base_dir, view)
    if plan["status"] != "ok":
        return {"status": plan["status"]}
    checkpointed: list[str] = []
    errors: dict[str, str] = {}
    for stream in plan["blocked_by"]:
        try:
            if checkpoint_stream(base_dir, stream, roots=roots) is not None:
                checkpointed.append(stream)
        except Exception as exc:  # noqa: BLE001 - that stream keeps its pin; reported
            errors[stream] = f"{type(exc).__name__}: {exc}"
    with _reporting(base_dir), _journal_lock(base_dir):
        plan = _prune_plan(base_dir, view)
        if plan["status"] != "ok":
            return {"status": plan["status"]}
        deleted = []
        for segment in plan["delete"]:
            segment.unlink()
            deleted.append(segment.name)
        segments = _segments(base_dir)
        if deleted:
            try:
                _load_index(base_dir, view, segments)
            except (OSError, ReplicationError):
                pass
        after = sum(os.stat(segment).st_size for segment in segments)
        result = {
            "status": "ok", "deleted": deleted, "checkpointed": checkpointed,
            "pinned_by": plan["blocked_by"], "bytes_before": plan["bytes"],
            "bytes_after": after,
            "oldest_seq": _segment_first(segments[0]) if segments else view.seq + 1,
            "head_seq": view.seq,
        }
    if errors:
        result["errors"] = errors
    if deleted:
        # History was cut: say so where an operator watching the box looks
        # (GET /admin/ops?kind=replication), not only in the daemon's own
        # output. Written after the journal lock is released; at most one
        # row per prune pass, and a pass that deleted nothing writes none.
        try:
            import object_ops_log

            object_ops_log.append_event(object_ops_log.REPLICATION, {
                "event": "journal_pruned", "segments_deleted": len(deleted),
                "oldest_seq": result["oldest_seq"], "head_seq": result["head_seq"],
                "bytes_before": result["bytes_before"], "bytes_after": result["bytes_after"],
                "checkpointed": checkpointed or None,
            }, base_dir=base_dir)
        except Exception:  # noqa: BLE001 - the prune happened; the report is extra
            pass
    return result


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


def _read_entries(base_dir: Path | str) -> Iterator[tuple[Path, bytes, dict[str, Any]]]:
    for segment in _segments(base_dir):
        try:
            handle = open(segment, "rb")
        except FileNotFoundError:
            continue  # pruned while we read: the chain check says if it matters
        with handle:
            for raw in handle:
                if not raw.endswith(b"\n"):
                    return
                line = raw[:-1]
                entry = _parse_line(line)
                if entry is None:
                    raise JournalCorruptError(f"journal line in {segment.name} is not an entry")
                yield segment, line, entry


def read_entries(base_dir: Path | str) -> Iterator[tuple[bytes, dict[str, Any]]]:
    """Every committed entry, oldest first, with its line. Takes no lock: a
    line without its newline (a write in progress) is not yielded."""
    for _segment, line, entry in _read_entries(base_dir):
        yield line, entry


def verify_chain(base_dir: Path | str) -> dict[str, Any]:
    """Check seq has no gap, every prev is the previous line's hash, every
    segment starts with the seq it is named by and the epoch never goes
    down. After pruning, the chain is checked from the first kept entry,
    whose prev is taken as given (``first_prev``). Returns {"count",
    "first_seq","first_prev","head_seq","head_hash","epoch"}; raises
    ReplayError on the first fault."""
    seq, prev, epoch, count = 0, "", 0, 0
    first_seq, first_prev = 0, ""
    current: Path | None = None
    for segment, line, entry in _read_entries(base_dir):
        if segment != current:
            current = segment
            if entry["seq"] != _segment_first(segment):
                raise ReplayError(f"segment {segment.name} starts with entry {entry['seq']}")
        if count == 0:
            if entry["seq"] == 1 and entry.get("prev") != "":
                raise ReplayError("the first entry's prev is not empty")
            first_seq, first_prev = entry["seq"], str(entry.get("prev", ""))
        else:
            if entry["seq"] != seq + 1:
                raise ReplayError(f"seq gap: {seq} then {entry['seq']}")
            if entry.get("prev") != prev:
                raise ReplayError(f"entry {entry['seq']}: prev does not match entry {seq}")
            if int(entry.get("epoch") or 0) < epoch:
                raise ReplayError(f"entry {entry['seq']}: epoch went down")
        seq, prev, epoch = entry["seq"], line_hash(line), int(entry.get("epoch") or 0)
        count += 1
    return {"count": count, "first_seq": first_seq, "first_prev": first_prev,
            "head_seq": seq, "head_hash": prev, "epoch": epoch}


TOKEN_FIELDS = ("token_hash", "name", "owner_user_id", "created_at", "revoked_at")


def replay_into(base_dir: Path | str, target_dir: Path | str, *,
                streams: Iterable[str] | None = None, after_seq: int = 0,
                start_dir: Path | str | None = None) -> dict[str, Any]:
    """Rebuild every journalled stream from the journal, into ``target_dir``
    (an empty data directory), checking each entry's before_rev against the
    row the replay holds. Raises ReplayError on any mismatch; a restore
    epoch marker cannot be replayed through and is an error.

    From an empty start (``after_seq`` 0) the journal must still begin at
    seq 1. After pruning, give ``after_seq`` and ``start_dir``: a data
    directory holding the replicated streams exactly as of entry
    ``after_seq``; the journal must still hold entry ``after_seq + 1``.

    Returns {"entries", "collections": {name: rows}, "head_seq"}."""
    import object_records

    wanted = set(streams) if streams is not None else None
    tables: dict[str, tuple[list[str], dict[str, dict[str, str]]]] = {}
    tokens: dict[str, dict[str, str]] | None = None
    chain = verify_chain(base_dir)
    if chain["count"] and chain["first_seq"] > after_seq + 1:
        raise ReplayError(f"the journal starts at entry {chain['first_seq']} (pruned); a replay "
                          f"after entry {after_seq} needs entry {after_seq + 1}")
    if after_seq and start_dir is None:
        raise ReplayError("a replay after an entry needs the data as of that entry")
    if start_dir is not None:
        for stream in sorted(wanted if wanted is not None else replicated_streams()):
            if stream == DEVICE_TOKENS_STREAM:
                tokens = _start_tokens(start_dir)
                continue
            if stream.startswith("@"):
                continue
            path = object_records.collection_records_file(stream, base_dir=start_dir)
            if path.exists():
                fields, records, _index = object_records._cache_entry(stream, path)
                tables[stream] = (list(fields), {str(row["id"]): dict(row) for row in records})

    count = 0
    for _line, entry in read_entries(base_dir):
        if entry["seq"] <= after_seq:
            continue
        count += 1
        stream, kind, body = entry.get("stream"), entry.get("kind"), entry.get("body") or {}
        if kind == KIND_EPOCH:
            if body.get("reason") == "restore":
                raise ReplayError(f"entry {entry['seq']}: a restore replaced data; replay "
                                  "cannot cross it")
            continue
        if kind == KIND_SETTLED:
            continue
        if wanted is not None and stream not in wanted:
            continue
        if kind == KIND_RECORD:
            fields, rows = tables.setdefault(stream, (["id"], {}))
            current = rows.get(body["id"])
            if row_rev(current) != body.get("before_rev", ""):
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
                if current is None or row_rev(current) != before_rev:
                    raise ReplayError(f"entry {entry['seq']}: pruned row {stream}/{record_id} "
                                      "does not match")
                rows.pop(record_id)
        elif kind == KIND_DEVICE_TOKEN:
            if tokens is None:
                tokens = {}
            key = str(body.get("token_hash") or "")
            current = tokens.get(key)
            if not key or row_rev(current) != body.get("before_rev", ""):
                raise ReplayError(f"entry {entry['seq']}: the replayed device token does not "
                                  "match before_rev")
            if body.get("row") is None:
                tokens.pop(key, None)
            else:
                tokens[key] = {name: str(body["row"].get(name) or "") for name in TOKEN_FIELDS}
        else:
            raise ReplayError(f"entry {entry['seq']}: kind {kind!r} is not replayed")

    target = Path(target_dir)
    for stream, (fields, rows) in sorted(tables.items()):
        path = object_records.collection_records_file(stream, base_dir=target)
        with applying(stream):
            object_records._write_collection_records(
                stream, path, fields, [rows[key] for key in sorted(rows)])
    if tokens is not None:
        import object_device_tokens

        with applying(DEVICE_TOKENS_STREAM):
            object_device_tokens.write_replayed_rows(tokens.values(), base_dir=target)
    collections = {stream: len(rows) for stream, (_f, rows) in tables.items()}
    if tokens is not None:
        collections[DEVICE_TOKENS_STREAM] = len(tokens)
    return {"entries": count, "head_seq": chain["head_seq"], "collections": collections}


def _start_tokens(start_dir: Path | str) -> dict[str, dict[str, str]]:
    import object_device_tokens

    return {row.token_hash: object_device_tokens.replicated_row(row)
            for row in object_device_tokens.read_rows(base_dir=start_dir)}


def token_digest(base_dir: Path | str) -> dict[str, Any]:
    """{"count","hash"} of the token store's replicated fields: sha256 over
    ``token_hash \\t name \\t owner \\t created_at \\t revoked_at \\n`` sorted
    by token_hash. last_used_at and the store's own seq are local."""
    import object_device_tokens

    rows = sorted(object_device_tokens.read_rows(base_dir=base_dir), key=lambda r: r.token_hash)
    digest = hashlib.sha256()
    for row in rows:
        rep = object_device_tokens.replicated_row(row)
        digest.update(("\t".join(rep[name] for name in TOKEN_FIELDS) + "\n").encode("utf-8"))
    return {"count": len(rows), "hash": digest.hexdigest()}


def schema_sha256(base_dir: Path | str, stream: str, *,
                  roots: Iterable[Path] | None = None) -> str:
    """A fingerprint of the rules a stream's rows were written under: sha256
    of the collection's schema as the server reads it (object_schemas.get_schema),
    in the journal's canonical JSON. "" when the collection has no schema and
    no rows yet. A follower holding a different schema would hold the same
    rows under different rules, so it compares this and stops rather than
    apply. For ``@device_tokens`` it covers the replicated field names.
    Raises what get_schema raises for a schema file that cannot be read."""
    if stream == DEVICE_TOKENS_STREAM:
        payload: Any = {"name": stream, "fields": [*TOKEN_FIELDS, "dns_row_id"]}
    else:
        import object_schemas

        try:
            payload = object_schemas.get_schema(stream, base_dir=base_dir, roots=roots)
        except object_schemas.SchemaNotFoundError:
            return ""
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def stream_digest(base_dir: Path | str, stream: str) -> dict[str, Any]:
    """collection_digest, or token_digest for ``@device_tokens``."""
    if stream == DEVICE_TOKENS_STREAM:
        return token_digest(base_dir)
    return collection_digest(base_dir, stream)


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
