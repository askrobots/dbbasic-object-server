"""The follower: a box that copies a primary's replicated collections by
pulling its journal (docs/http-api-contract.md, "Replication") and takes no
writes of its own to them.

Off unless configured. A box is a follower when replication is on
(DBBASIC_ENABLE_REPLICATION) and DBBASIC_FOLLOWER_OF names the primary's base
URL. Then every collection named in DBBASIC_REPLICATION_COLLECTIONS (and the
device-token store, when ``@device_tokens`` is named) is read-only here: the
only writes it takes are the primary's entries, stored by ``pull_once``.
Without DBBASIC_FOLLOWER_OF nothing here runs, nothing is read or written,
and ``refuse_follower_write`` costs one environment lookup.

What is here (phases 4 and 5 of the replication plan):

  * ``pull_once(base_dir)``: one pull. A plain function the daemon will call
    on a timer and that tests and the harness step by hand. Seeds from
    snapshots when it has no position (or the primary says the position is
    gone), then pages through ``GET /replication/changes`` applying entries
    in order, writing its position after EVERY entry.
  * ``apply_entry``: store one entry. Storage level: no schema validation,
    no defaults, no computed fields, no transitions, no unique or locked_when
    check, no locked checks, no hook, no rollup, no event, no handler. The
    primary already ran every gate, and its reactions (a rollup's parent
    update) arrive as entries of their own. Each row is stored only when its
    current rev is the entry's ``before_rev``; at ``after_rev`` it is already
    there; anything else is a divergence and nothing is written.
  * ``digest_once(base_dir)``: compare each followed stream's digest with
    the primary's, for a stream whose copy here is exactly the one the
    primary's digest describes. A difference is a divergence, even for a row
    no entry ever touches (a hand edit, a bad disk). The daemon runs it.
  * ``admin_status`` (GET /admin/replication, /admin/ops) and
    ``sync_attention`` (one attention item while a divergence stands).
  * ``refuse_follower_write(stream)``: the read-only choke point, called
    beside every ``_refuse_write_in_check`` in object_records, by compaction,
    by a package's seed copy, by the token store's issue/revoke, and by the
    two raw writers as a second line. Raises FollowerReadOnlyError, which
    the server answers 409 naming the primary.

State lives in ``data/replication/follower.json`` (owner-only, temp file and
rename): position ``(epoch, seq, chain)``, each collection's snapshot floor,
the state (``ok``, ``reseeding``, ``diverged``, ``schema_mismatch``,
``unreachable``, ``unauthorized``, ``not_primary``, ``misconfigured``,
``rejected``, ``local_error``), the backoff, the last error and the divergence. It never
holds the key.

Order of a record and its position. Two files cannot be written at once, so
the entry is stored first and the position written second, after every
entry. A crash between them replays one entry, which the ``after_rev`` rule
skips. Against a power loss too: the stored rows are fsynced (a rewrite's
temp file before its rename, the file and its directory after) before the
position is written, and follower.json is fsynced (temp file, then its
directory) before the next entry is stored, so the position on disk is
never ahead of the rows, nor more than one entry behind them. That costs a
few fsyncs per entry; a follower catching up is bounded by them. (Writing the position once per page would be wrong: two entries for
one row replayed after a crash look like a divergence.) The audit line the
primary wrote (``body.change``) is appended after the row, as the primary
does; a crash between those two loses that one line, exactly as on the
primary.

Everything from the primary is untrusted input. Before anything is written:
the answer must be JSON of the documented shape and under a size cap; each
entry's ``seq`` must follow the last and its ``prev`` must be the hash of
the last (a skip stub moves the chain without content); its ``epoch`` must
be the page's; a stream must be one this box follows (collection names are
letters, digits and underscores, so no path can be formed from one); a row
must be strings under TSV-safe field names whose ``id`` is the entry's id;
an entry's ``after_rev`` must be the rev of its ``after`` row, recomputed
here. A kind this box does not know stops the pull, as the contract says.

The key (``drk_``) is read from DBBASIC_FOLLOWER_KEY_FILE on every pull. The
file must be owner-only (no group or other bits) and a regular file; it is
never copied, logged, put in follower.json or in an error text. Requests
never follow a redirect, so the key is only ever sent to the configured URL.

Standard library only.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import random
import re
import socket
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

import object_replication_journal as journal

try:  # pragma: no cover - POSIX everywhere this server runs
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

FOLLOWER_OF_ENV = "DBBASIC_FOLLOWER_OF"
FOLLOWER_KEY_FILE_ENV = "DBBASIC_FOLLOWER_KEY_FILE"
ALLOW_HTTP_ENV = "DBBASIC_REPLICATION_ALLOW_HTTP"
REPLACE_LOCAL_DATA_ENV = "DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA"
TOKEN_STALE_ENV = "DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS"
TOKEN_STALE_DEFAULT_SECONDS = 900
FOLLOWER_FILE = "follower.json"
PULL_LOCK_FILE = "follower.lock"
FOLLOWER_FORMAT = 1

STATE_OK = "ok"
STATE_RESEEDING = "reseeding"
STATE_DIVERGED = "diverged"
STATE_SCHEMA_MISMATCH = "schema_mismatch"
STATE_UNREACHABLE = "unreachable"
STATE_UNAUTHORIZED = "unauthorized"
STATE_NOT_PRIMARY = "not_primary"
STATE_MISCONFIGURED = "misconfigured"
STATE_REJECTED = "rejected"
STATE_LOCAL_ERROR = "local_error"
# Stopped until a person looks (request_reseed): pulling more would build on
# copies that already differ, or store rows under rules the primary does not use.
STOPPED_STATES = frozenset({STATE_DIVERGED, STATE_SCHEMA_MISMATCH})

PAGE_LIMIT = 500
# Each socket read waits at most REQUEST_TIMEOUT_SECONDS; a whole request
# (connect, headers, body) is cut at REQUEST_DEADLINE_SECONDS, however the
# primary paces its bytes.
REQUEST_TIMEOUT_SECONDS = 20.0
REQUEST_DEADLINE_SECONDS = 120.0
BACKOFF_CAP_SECONDS = 60.0
MAX_PAGES_PER_PULL = 1000
# What an answer may cost before it is parsed. json.loads spends about 40
# bytes per token (a comma, colon, bracket or brace), so a page of bare
# ``{}`` costs some 25 times its size; the token count bounds that, the
# byte count bounds the strings.
#
# A changes page (PAGE_LIMIT entries) is refused over 8 MiB or 1M tokens:
# a page of ordinary rows is well under both (500 entries of 20 fields is
# ~60k tokens). The primary has no cap on one entry short of a 16 MiB field
# (object_records.MAX_TSV_FIELD_BYTES), so a page over either bound is asked
# again one entry at a time, under ENTRY_MAX_BYTES: room for an entry's
# before and after copies of one such field, JSON escaping included. One
# entry over that stops the pull as rejected.
#
# A snapshot is refused by the primary above 64 MiB, so that cap stays; its
# token bound (8M, ~320 MB parsed) is what a 64 MiB snapshot of short rows
# needs, and keeps a crafted one far from the ~1.5 GB 64 MiB of ``{}`` costs.
CHANGES_MAX_BYTES = 8 * 1024 * 1024
ENTRY_MAX_BYTES = 48 * 1024 * 1024
PAGE_MAX_TOKENS = 1_000_000
SNAPSHOT_MAX_BYTES = 64 * 1024 * 1024 + 64 * 1024
SNAPSHOT_MAX_TOKENS = 8_000_000
# A page nests five deep (page, entries, entry, body, row); an error body
# less. Anything deeper is not an answer of the contract.
MAX_JSON_DEPTH = 16
ERROR_BODY_MAX_BYTES = 65536
ERROR_TEXT_MAX = 300
MAX_FIELDS = 1024
MAX_PRUNE_IDS = 1000

_KEY_RE = re.compile(r"drk_[a-z2-7]{32}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_COLLECTION_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_RECORD_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_TOKEN_HASH_RE = re.compile(r"sha256:[0-9a-f]{64}")
# C0, DEL, C1 (\x85 is a line break to some readers) and the Unicode line
# and paragraph separators: none may reach a log line or a row from the
# primary's text.
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_TOKEN_ROW_FIELDS = frozenset({*journal.TOKEN_FIELDS, "dns_row_id"})
_KNOWN_KINDS = frozenset({journal.KIND_RECORD, journal.KIND_PRUNE, journal.KIND_DEVICE_TOKEN,
                          journal.KIND_EPOCH, journal.KIND_SETTLED})
_ENTRY_KEYS = frozenset({"seq", "epoch", "prev", "at", "stream", "kind", "body"})


class FollowerReadOnlyError(journal.NotPrimaryError):
    """A write to a collection this box follows. Answered 409 naming the
    primary (object_server). ``stream`` is the collection (or
    ``@device_tokens``), ``primary`` the URL writes go to."""

    def __init__(self, stream: str, primary: str | None) -> None:
        self.stream = stream
        self.primary = primary
        super().__init__(f"This box is a follower for {stream}; write to the primary"
                         + (f" at {primary}" if primary else ""))


@dataclass(frozen=True)
class FollowerSettings:
    primary: str
    key_file: str
    streams: frozenset[str]


# --- configuration and the choke point ---------------------------------------------


def configured(env: Mapping[str, str] | None = None) -> bool:
    """Whether this box is configured as a follower (cheap, never raises)."""
    source = os.environ if env is None else env
    return bool(str(source.get(FOLLOWER_OF_ENV, "")).strip()) and journal.enabled(
        dict(source) if env is not None else None)


def primary_url() -> str | None:
    raw = os.environ.get(FOLLOWER_OF_ENV, "").strip()
    return raw.rstrip("/") or None


def follower_settings(env: Mapping[str, str] | None = None) -> FollowerSettings | None:
    """The follower settings, checked, or None when this box is not a
    follower. ReplicationConfigError names what is wrong. With replication
    off they are not read (journal.settings does the same)."""
    source = os.environ if env is None else env
    raw = str(source.get(FOLLOWER_OF_ENV, "")).strip()
    if not raw:
        return None
    parsed_settings = journal.settings(source)
    if not parsed_settings.enabled:
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise journal.ReplicationConfigError(f"{FOLLOWER_OF_ENV} is not a URL: {exc}") from exc
    allow_http = str(source.get(ALLOW_HTTP_ENV, "")).strip().lower() in {"1", "true", "yes", "on"}
    if parts.scheme not in ({"https", "http"} if allow_http else {"https"}):
        raise journal.ReplicationConfigError(
            f"{FOLLOWER_OF_ENV} must be an https:// URL (the key travels with every request); "
            f"http:// is accepted only with {ALLOW_HTTP_ENV}=true, on a network you trust")
    if not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        raise journal.ReplicationConfigError(
            f"{FOLLOWER_OF_ENV} must be the primary's base URL: a host, no user name or "
            "password, no query and no fragment")
    key_file = str(source.get(FOLLOWER_KEY_FILE_ENV, "")).strip()
    if not key_file or not os.path.isabs(key_file):
        raise journal.ReplicationConfigError(
            f"{FOLLOWER_OF_ENV} is set, so {FOLLOWER_KEY_FILE_ENV} must name the file (an "
            "absolute path, owner-only) holding the replication key the primary issued")
    return FollowerSettings(primary=raw.rstrip("/"), key_file=key_file,
                            streams=parsed_settings.collections)


def refuse_follower_write(stream: str) -> None:
    """The read-only choke point. Raises FollowerReadOnlyError for a write
    to a stream this box follows, unless the write is the follower storing
    an entry (inside journal.applying). One environment lookup when this
    box is not a follower."""
    if not os.environ.get(FOLLOWER_OF_ENV):
        return
    if not journal.is_replicated(stream) or journal.is_applying(stream):
        return
    raise FollowerReadOnlyError(stream, primary_url())


def follows(stream: str) -> bool:
    """True when ``stream`` is read-only here because this box follows it."""
    return bool(os.environ.get(FOLLOWER_OF_ENV)) and journal.is_replicated(stream)


def _replace_local_data_allowed(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return str(source.get(REPLACE_LOCAL_DATA_ENV, "")).strip().lower() in {
        "1", "true", "yes", "on"}


def local_data_streams(base_dir: Path | str, streams: Iterable[str]) -> list[str]:
    """The followed streams that already hold rows on this box's disk. A
    stream whose file cannot be read counts as holding rows (fail closed:
    the first reseed would replace it)."""
    import object_device_tokens
    import object_records

    held = []
    for stream in sorted(streams):
        try:
            if stream == journal.DEVICE_TOKENS_STREAM:
                rows = object_device_tokens.read_rows(base_dir=base_dir)
            else:
                path = object_records.collection_records_file(stream, base_dir=base_dir)
                rows = (object_records._read_collection_records(stream, base_dir=base_dir)
                        if path.exists() else [])
        except (OSError, ValueError):
            rows = [None]
        if rows:
            held.append(stream)
    return held


def adopt_role(base_dir: Path | str, settings: FollowerSettings) -> tuple[dict[str, Any], str | None]:
    """journal.adopt_follower_role, guarded: a box that is not yet a follower
    and already holds rows in a followed collection is not made one, because
    the first reseed replaces every followed collection with the primary's
    copy. Returns (state.json, refusal); with a refusal nothing changed.
    DBBASIC_FOLLOWER_REPLACE_LOCAL_DATA=1 says the local rows may go."""
    current = journal.read_state(base_dir)
    if (current is None or current.get("role") != journal.ROLE_FOLLOWER) \
            and not _replace_local_data_allowed():
        held = local_data_streams(base_dir, settings.streams)
        if held:
            return dict(current or {}), (
                f"{', '.join(held)} already hold rows on this box, and following "
                f"{settings.primary} would replace them with the primary's copy; nothing "
                f"was replaced. Move this box's data away, or set {REPLACE_LOCAL_DATA_ENV}=1 "
                "to let the first reseed replace it")
    return journal.adopt_follower_role(base_dir, settings.primary), None


# --- follower.json ---------------------------------------------------------------------


def follower_path(base_dir: Path | str) -> Path:
    return journal.replication_dir(base_dir) / FOLLOWER_FILE


def _utc(moment: float) -> str:
    return datetime.fromtimestamp(moment, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(text: Any) -> float | None:
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _fresh_state(primary: str | None) -> dict[str, Any]:
    return {"format": FOLLOWER_FORMAT, "primary": primary, "epoch": 0, "seq": None,
            "chain": "", "floors": {}, "state": STATE_RESEEDING, "reseeds": 0,
            "reseed_started": False, "failures": 0, "next_attempt_at": None,
            "last_ok_at": None, "last_applied_at": None, "last_attempt_at": None,
            "divergence": None, "last_error": None,
            # Phase 5: what the ops page and the digest pass read.
            "primary_head_seq": None, "caught_up_at": None, "applied_seqs": {},
            "last_digest_at": None, "last_digest": None}


def read_follower_state(base_dir: Path | str) -> dict[str, Any] | None:
    """follower.json as stored, or None when there is none (or it cannot be
    read: the caller then starts over with a reseed)."""
    try:
        payload = json.loads(follower_path(base_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _load(base_dir: Path | str, primary: str) -> dict[str, Any]:
    state = read_follower_state(base_dir)
    if state is None or state.get("format") != FOLLOWER_FORMAT:
        return _fresh_state(primary)
    merged = {**_fresh_state(primary), **state}
    if not isinstance(merged.get("floors"), dict):
        merged["floors"] = {}
    if not isinstance(merged.get("applied_seqs"), dict):
        merged["applied_seqs"] = {}
    if merged.get("primary") != primary:
        # Pointed at another primary: its history is not this one's.
        merged.update(primary=primary, seq=None, chain="", floors={}, epoch=0,
                      state=STATE_RESEEDING, reseed_started=False, divergence=None,
                      applied_seqs={}, primary_head_seq=None, caught_up_at=None)
    return merged


def _save(base_dir: Path | str, state: dict[str, Any]) -> None:
    path = follower_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(state, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, path)
    _fsync_directory(path.parent)


def _fsync_directory(directory: Path) -> None:
    """Make a rename in ``directory`` durable (no-op where a directory
    cannot be opened for it)."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _make_durable(base_dir: Path | str, stream: str) -> None:
    """Put what was just stored for ``stream`` on the disk, before the
    position that counts it is saved: the rows file and the change log
    (fsync), and the directories holding them (the renames). A records
    rewrite already fsynced its temp file (object_records, inside
    journal.applying)."""
    import object_device_tokens
    import object_record_changes
    import object_records

    if stream == journal.DEVICE_TOKENS_STREAM:
        paths = [object_device_tokens.device_tokens_path(base_dir)]
    else:
        paths = [object_records.collection_records_file(stream, base_dir=base_dir),
                 object_record_changes.record_changes_file(stream, base_dir=base_dir)]
    directories: list[Path] = []
    for path in paths:
        try:
            fd = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            continue
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        if path.parent not in directories:
            directories.append(path.parent)
    for directory in directories:
        _fsync_directory(directory)


def token_stale_seconds(env: Mapping[str, str] | None = None) -> int:
    """DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS: a whole number of seconds, at
    least 1; anything else is the default (900)."""
    source = os.environ if env is None else env
    raw = str(source.get(TOKEN_STALE_ENV, "")).strip()
    try:
        value = int(raw)
    except ValueError:
        return TOKEN_STALE_DEFAULT_SECONDS
    return value if value >= 1 else TOKEN_STALE_DEFAULT_SECONDS


_STATE_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any] | None]] = {}


def _cached_follower_state(base_dir: Path | str) -> dict[str, Any] | None:
    """read_follower_state, re-read only when follower.json changed (one
    stat per call): device-token requests ask on every request."""
    path = follower_path(base_dir)
    try:
        info = os.stat(path)
    except OSError:
        return None
    signature = (info.st_mtime_ns, info.st_size)
    cached = _STATE_CACHE.get(str(path))
    if cached is not None and cached[0] == signature:
        return cached[1]
    state = read_follower_state(base_dir)
    _STATE_CACHE[str(path)] = (signature, state)
    return state


def device_tokens_stale(base_dir: Path | str, *, now: float | None = None) -> str | None:
    """Why device tokens must not authenticate here just now, or None.

    Only on a follower of ``@device_tokens``: a revoke on the primary
    reaches this box with the next good pull, so while the copy may be
    out of date a token is refused (503, try again) rather than trusted.
    Out of date: stopped (diverged, schema_mismatch), or no good pull for
    over DBBASIC_FOLLOWER_TOKEN_STALE_SECONDS (default 900), or none yet."""
    if not follows(journal.DEVICE_TOKENS_STREAM):
        return None
    state = _cached_follower_state(base_dir)
    if state is None:
        return "this follower has not copied the device tokens yet"
    if state.get("state") in STOPPED_STATES:
        return f"this follower is stopped ({state.get('state')})"
    last_ok = _parse_utc(state.get("last_ok_at"))
    moment = time.time() if now is None else now
    if last_ok is None or moment - last_ok > token_stale_seconds():
        return "this follower's copy of the device tokens may be out of date"
    return None


def follower_status(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any]:
    """What follower.json says, for a person: state, position, seconds since
    the last good pull, the last error and the divergence."""
    state = read_follower_state(base_dir) or _fresh_state(primary_url())
    moment = time.time() if now is None else now
    last_ok = _parse_utc(state.get("last_ok_at"))
    return {
        "state": state.get("state"), "primary": state.get("primary"),
        "epoch": state.get("epoch"), "seq": state.get("seq"),
        "seconds_since_last_ok": None if last_ok is None else max(0, int(moment - last_ok)),
        "reseeds": state.get("reseeds", 0), "divergence": state.get("divergence"),
        "last_error": state.get("last_error"), "failures": state.get("failures", 0),
    }


def request_reseed(base_dir: Path | str) -> dict[str, Any]:
    """A person has looked at a divergence (or installed the right package
    after a schema mismatch): clear it, and make the next pull reseed. The
    divergence stays in the ops log.

    Under the pull lock: a pull or digest pass running now would save the
    follower.json it loaded before this, and the request would be lost
    without a word. While one runs this raises FollowerBusyError (a route
    answers 409, try again)."""
    settings = follower_settings()
    if settings is None:
        raise journal.ReplicationConfigError(f"this box is not a follower ({FOLLOWER_OF_ENV})")
    with _pull_lock(base_dir) as mine:
        if not mine:
            raise FollowerBusyError("a pull or digest pass is running on this follower; "
                                    "ask again in a moment")
        state = _load(base_dir, settings.primary)
        state.update(state=STATE_RESEEDING, reseed_started=False, divergence=None,
                     next_attempt_at=None, failures=0)
        _save(base_dir, state)
        return state


class FollowerBusyError(journal.ReplicationError):
    """Another pull or digest pass holds this follower's pull lock."""


# --- the key and the transport -----------------------------------------------------------


class KeyFileError(Exception):
    """The key file cannot be used. The text names the file, never its contents."""


def read_key(path: str) -> str:
    """The drk_ key in ``path``: a regular, owner-only file holding the key."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise KeyFileError(f"the key file {path} cannot be opened ({exc.strerror})") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise KeyFileError(f"the key file {path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise KeyFileError(
                f"the key file {path} belongs to another user (uid {info.st_uid}); it must be "
                "owned by the user this server runs as")
        if info.st_mode & 0o077:
            raise KeyFileError(
                f"the key file {path} can be read by others (mode "
                f"{stat.S_IMODE(info.st_mode):04o}); make it owner-only (chmod 600)")
        raw = os.read(fd, 256)
    finally:
        os.close(fd)
    text = raw.decode("ascii", "replace").strip()
    if not _KEY_RE.fullmatch(text):
        raise KeyFileError(f"the key file {path} does not hold a replication key (drk_...)")
    return text


def write_key_file(path: Path | str, key: str) -> None:
    """Store a key the primary issued, owner-only (for operators and tests)."""
    if not _KEY_RE.fullmatch(key):
        raise ValueError("not a replication key")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_EXCL, 0o600)
    try:
        os.write(fd, key.encode("ascii") + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, target)


class Unreachable(Exception):
    """The primary could not be asked (connection, TLS, timeout, a cut-off answer)."""


@dataclass
class Answer:
    status: int
    headers: dict[str, str]
    body: bytes


# A transport takes (route, query, max_bytes) and returns an Answer, or
# raises Unreachable. Tests pass one that calls a primary in process.
Transport = Callable[[str, dict[str, str], int], Answer]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error: the key goes to the configured URL only."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


class _Connections:
    """The sockets one request opened, so its deadline can cut them:
    shutting a socket down ends a read blocked in another thread. Kept from
    connect on (http.client lets go of a socket once the headers are read;
    the response still reads from it)."""

    def __init__(self) -> None:
        self.sockets: list[Any] = []
        self.expired = False
        self._lock = threading.Lock()

    def track(self, http_class: Any) -> Any:
        connections = self

        class Tracked(http_class):  # type: ignore[misc, valid-type]
            def connect(self) -> None:
                super().connect()
                connections.add(self.sock)

        return Tracked

    def add(self, sock: Any) -> None:
        with self._lock:
            self.sockets.append(sock)
            expired = self.expired
        if expired:
            self._cut(sock)

    def expire(self) -> None:
        with self._lock:
            self.expired = True
            sockets = list(self.sockets)
        for sock in sockets:
            self._cut(sock)

    @staticmethod
    def _cut(sock: Any) -> None:
        with contextlib.suppress(OSError, ValueError):
            sock.shutdown(socket.SHUT_RDWR)


def _tracked(handler_class: type, connections: _Connections) -> Any:
    class Tracked(handler_class):  # type: ignore[misc, valid-type]
        def do_open(self, http_class, req, **kwargs):  # noqa: ANN001
            return super().do_open(connections.track(http_class), req, **kwargs)
    return Tracked()


def _opener(connections: _Connections) -> urllib.request.OpenerDirector:
    """No proxy (the environment's *_proxy variables are ignored: the key
    goes to the configured URL and nowhere else), no redirect, and every
    connection tracked for the deadline."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _NoRedirect,
        _tracked(urllib.request.HTTPHandler, connections),
        _tracked(urllib.request.HTTPSHandler, connections))


def http_transport(settings: FollowerSettings, key: str) -> Transport:
    def call(route: str, query: dict[str, str], max_bytes: int) -> Answer:
        url = f"{settings.primary}/replication/{route}?{urllib.parse.urlencode(query)}"
        req = urllib.request.Request(url, method="GET")
        req.add_unredirected_header("Authorization", f"Bearer {key}")
        req.add_unredirected_header("Accept", "application/json")
        connections = _Connections()
        timer = threading.Timer(REQUEST_DEADLINE_SECONDS, connections.expire)
        timer.daemon = True
        timer.start()
        try:
            return _request(_opener(connections), req, max_bytes, connections)
        finally:
            timer.cancel()

    return call


def _request(opener: urllib.request.OpenerDirector, req: urllib.request.Request,
             max_bytes: int, connections: _Connections) -> Answer:
    late = f"the answer took longer than {REQUEST_DEADLINE_SECONDS:g}s"
    try:
        response = opener.open(req, timeout=REQUEST_TIMEOUT_SECONDS)
    except urllib.error.HTTPError as exc:
        response = exc
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
        if connections.expired:
            raise Unreachable(late) from None
        reason = getattr(exc, "reason", exc)
        raise Unreachable(f"{type(exc).__name__}: {reason}"[:ERROR_TEXT_MAX]) from None
    try:
        with response:
            chunks: list[bytes] = []
            left = max_bytes + 1
            while left > 0:
                chunk = response.read1(min(left, 1 << 20)) if hasattr(response, "read1") \
                    else response.read(left)
                if not chunk:
                    break
                chunks.append(chunk)
                left -= len(chunk)
            body = b"".join(chunks)
            status = int(response.status if hasattr(response, "status") else response.code)
            headers = {name.lower(): value for name, value in response.headers.items()}
    except (OSError, ValueError, http.client.HTTPException) as exc:
        if connections.expired:
            raise Unreachable(late) from None
        raise Unreachable(f"the answer was cut off ({type(exc).__name__})") from None
    if connections.expired:
        # A socket shut down at the deadline reads as the end of the body.
        raise Unreachable(late)
    return Answer(status, headers, body)


# --- reading the primary's answers -----------------------------------------------------------


class _Rejected(Exception):
    """The primary's answer cannot be used (shape, size, sequence)."""


class _ChainBroken(Exception):
    """An entry's prev is not the hash of the entry before it."""


class _TooBig(_Rejected):
    """An answer over its byte or token bound (refused before parsing)."""


# Strings are blanked in two passes, each one left-to-right match per
# position with no backtracking, so linear in C: first every escape pair
# (a backslash and the byte after it) becomes one plain byte, then every
# "..." left, which now cannot hold a quote, becomes a 0. A quote that is
# still there opened a string that never closes. (One pattern for an
# escaped string, ``"[^"\\]*(?:\\.[^"\\]*)*"``, was quadratic on an
# unclosed quote followed by many escaped quotes: .sub retried it from
# every escaped quote.) A backslash outside a string is not JSON, and
# json.loads stops there, so treating it as an escape cannot hide cost
# from the counts below.
_ESCAPE_RE = re.compile(rb"\\.", re.S)
_PLAIN_STRING_RE = re.compile(rb'"[^"]*"')
_NOT_NESTING = bytes(byte for byte in range(256) if byte not in b"[]{}")
_INNERMOST_RE = re.compile(rb"\[\]|\{\}")


def _prescan(body: bytes, max_bytes: int, max_tokens: int) -> None:
    """Refuse an answer json.loads must not be given: over ``max_bytes``,
    a string that never closes, over ``max_tokens`` (what parsing costs in
    memory), or nested deeper than MAX_JSON_DEPTH (what parsing costs in
    stack). Linear in the body's size, in C: the strings are blanked, then
    the nesting is peeled one level per pass (at most MAX_JSON_DEPTH)."""
    if len(body) > max_bytes:
        raise _TooBig(f"the answer is over {max_bytes} bytes")
    bare = _PLAIN_STRING_RE.sub(b"0", _ESCAPE_RE.sub(b"_", body))
    if b'"' in bare:
        raise _Rejected("the answer has a string that never closes")
    tokens = bare.count(b",") + bare.count(b":") + bare.count(b"[") + bare.count(b"{")
    if tokens > max_tokens:
        raise _TooBig(f"the answer has over {max_tokens} JSON tokens")
    nesting = bare.translate(None, _NOT_NESTING)
    del bare
    for _level in range(MAX_JSON_DEPTH):
        if not nesting:
            return
        nesting = _INNERMOST_RE.sub(b"", nesting)
    if nesting:
        raise _Rejected(f"the answer nests deeper than {MAX_JSON_DEPTH} levels or is unbalanced")


def _json_answer(answer: Answer, max_bytes: int, max_tokens: int = PAGE_MAX_TOKENS) -> Any:
    _prescan(answer.body, max_bytes, max_tokens)
    try:
        return json.loads(answer.body.decode("utf-8"),
                          parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise _Rejected(f"the answer is not JSON ({type(exc).__name__})") from None


def _error_payload(answer: Answer) -> Any:
    """The JSON of an error answer, or None: an error body is read only for
    its code, so anything odd about it is just no code."""
    try:
        return _json_answer(Answer(answer.status, answer.headers,
                                   answer.body[:ERROR_BODY_MAX_BYTES]),
                            ERROR_BODY_MAX_BYTES, ERROR_BODY_MAX_BYTES)
    except _Rejected:
        return None


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _field_name_ok(name: Any) -> bool:
    return (isinstance(name, str) and 0 < len(name) <= 256 and name.strip() == name
            and not _CONTROL_RE.search(name) and name != "_op")


def _check_row(row: Any, where: str, *, record_id: str | None = None) -> dict[str, str]:
    if not isinstance(row, dict) or len(row) > MAX_FIELDS:
        raise _Rejected(f"{where}: a row must be an object of at most {MAX_FIELDS} fields")
    for name, value in row.items():
        if not _field_name_ok(name):
            raise _Rejected(f"{where}: a field name is not usable")
        if not isinstance(value, str) or "\x00" in value:
            raise _Rejected(f"{where}: field {name!r} is not a string")
    rid = row.get("id")
    if not isinstance(rid, str) or not _RECORD_ID_RE.fullmatch(rid):
        raise _Rejected(f"{where}: the row's id is not a record id")
    if record_id is not None and rid != record_id:
        raise _Rejected(f"{where}: the row's id is not the entry's id")
    return row


def _check_fields(fields: Any, where: str) -> list[str]:
    if (not isinstance(fields, list) or not fields or len(fields) > MAX_FIELDS
            or not all(_field_name_ok(name) for name in fields)
            or len(set(fields)) != len(fields) or "id" not in fields):
        raise _Rejected(f"{where}: fields must be a list of field names including id")
    return fields


def _check_rev(value: Any, where: str, *, empty: bool) -> str:
    if not isinstance(value, str) or not (_HASH_RE.fullmatch(value) or (empty and value == "")):
        raise _Rejected(f"{where}: a rev is not a hash")
    return value


def _check_token_row(row: Any, where: str, token_hash: str) -> dict[str, str]:
    if not isinstance(row, dict) or not set(row) <= _TOKEN_ROW_FIELDS:
        raise _Rejected(f"{where}: a token row carries fields it should not")
    for name in journal.TOKEN_FIELDS:
        if not isinstance(row.get(name, ""), str):
            raise _Rejected(f"{where}: token field {name} is not a string")
    for name, value in row.items():
        if not isinstance(value, str) or _CONTROL_RE.search(value):
            raise _Rejected(f"{where}: token field {name} is not usable")
    if row.get("token_hash") != token_hash or not row.get("name"):
        raise _Rejected(f"{where}: the token row is not the entry's")
    return row


def validate_entry(entry: Any, *, seq: int, chain: str, epoch: int,
                   streams: frozenset[str]) -> dict[str, Any]:
    """Check one entry (not a stub) against the position before it and the
    contract's shapes. Returns it; raises _Rejected or _ChainBroken. The
    body is checked in full only for a stream this box follows (it is the
    only one stored)."""
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise _Rejected(f"entry after {seq}: not an entry")
    if not _is_int(entry["seq"]) or entry["seq"] != seq + 1:
        raise _Rejected(f"entry after {seq}: seq {entry['seq']!r} does not follow")
    if entry["prev"] != chain:
        raise _ChainBroken(f"entry {entry['seq']}: prev is not the hash of entry {seq}")
    where = f"entry {entry['seq']}"
    if not _is_int(entry["epoch"]) or entry["epoch"] != epoch:
        raise _Rejected(f"{where}: epoch {entry['epoch']!r} is not the page's {epoch}")
    kind, stream, body = entry["kind"], entry["stream"], entry["body"]
    if kind not in _KNOWN_KINDS:
        # The contract: a follower that meets a kind it does not know stops.
        raise _Rejected(f"{where}: kind {kind!r} is not one this box knows")
    if not isinstance(stream, str) or not isinstance(body, dict):
        raise _Rejected(f"{where}: stream or body missing")
    if stream not in streams:
        return entry
    if kind == journal.KIND_RECORD:
        if stream.startswith("@") or not _COLLECTION_RE.fullmatch(stream):
            raise _Rejected(f"{where}: a record entry for {stream!r}")
        action, record_id = body.get("action"), body.get("id")
        if action not in ("create", "update", "delete"):
            raise _Rejected(f"{where}: action {action!r}")
        if not isinstance(record_id, str) or not _RECORD_ID_RE.fullmatch(record_id):
            raise _Rejected(f"{where}: the id is not a record id")
        before, after = body.get("before"), body.get("after")
        if (before is None) != (action == "create") or (after is None) != (action == "delete"):
            raise _Rejected(f"{where}: before/after do not fit action {action}")
        if before is not None:
            _check_row(before, where, record_id=record_id)
        if after is not None:
            _check_row(after, where, record_id=record_id)
        _check_rev(body.get("before_rev"), where, empty=action == "create")
        if _check_rev(body.get("after_rev"), where, empty=action == "delete") != \
                journal.row_rev(after):
            raise _Rejected(f"{where}: after_rev is not the rev of the row it carries")
        if body["before_rev"] != journal.row_rev(before):
            # A create's is "" (no row): never a rev, or a create could
            # replace a row this box holds.
            raise _Rejected(f"{where}: before_rev is not the rev of the row it carries")
        fields = _check_fields(body.get("fields"), where)
        for row in (before, after):
            if row is not None and not set(row) <= set(fields):
                raise _Rejected(f"{where}: a row has a field the entry's fields do not name")
        change = body.get("change")
        if change is not None and (
                not isinstance(change, dict) or change.get("collection") != stream
                or change.get("record_id") != record_id
                or change.get("action") not in ("create", "update", "delete")):
            raise _Rejected(f"{where}: change is not this entry's audit line")
    elif kind == journal.KIND_PRUNE:
        if stream.startswith("@") or not _COLLECTION_RE.fullmatch(stream):
            raise _Rejected(f"{where}: a prune entry for {stream!r}")
        removed = body.get("removed")
        if not isinstance(removed, list) or len(removed) > MAX_PRUNE_IDS:
            raise _Rejected(f"{where}: removed must be a list of at most {MAX_PRUNE_IDS}")
        for pair in removed:
            if (not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                    or not _RECORD_ID_RE.fullmatch(pair[0])):
                raise _Rejected(f"{where}: removed holds something that is not [id, rev]")
            _check_rev(pair[1], where, empty=False)
    elif kind == journal.KIND_DEVICE_TOKEN:
        if stream != journal.DEVICE_TOKENS_STREAM:
            raise _Rejected(f"{where}: a device_token entry for {stream!r}")
        token_hash = body.get("token_hash")
        if not isinstance(token_hash, str) or not _TOKEN_HASH_RE.fullmatch(token_hash):
            raise _Rejected(f"{where}: token_hash is not a token hash")
        before, row = body.get("before"), body.get("row")
        if before is not None:
            _check_token_row(before, where, token_hash)
        if row is not None:
            _check_token_row(row, where, token_hash)
        if _check_rev(body.get("after_rev"), where, empty=True) != journal.row_rev(row):
            raise _Rejected(f"{where}: after_rev is not the rev of the row it carries")
        if _check_rev(body.get("before_rev"), where, empty=True) != journal.row_rev(before):
            raise _Rejected(f"{where}: before_rev is not the rev of the row it carries")
    return entry


# --- applying ------------------------------------------------------------------------


def apply_entry(base_dir: Path | str, entry: dict[str, Any], *,
                floors: Mapping[str, int], streams: frozenset[str],
                roots: Iterable[Path] | None = None) -> tuple[str, dict[str, Any] | None]:
    """Store one validated entry. Returns (outcome, divergence): outcome is
    "applied", "present" (already stored), "skipped" (nothing to store: a
    marker, a stream not followed, or at or below the stream's snapshot
    floor) or "diverged" (nothing written; divergence says what differs).

    Storage level, on purpose: it performs no gate and no reaction (see the
    module docstring). Every write is inside journal.applying(stream), the
    one cover refuse_follower_write lets through."""
    import object_device_tokens
    import object_record_changes
    import object_records

    kind, stream, body = entry["kind"], entry["stream"], entry["body"]
    if kind in (journal.KIND_EPOCH, journal.KIND_SETTLED) or stream not in streams:
        return "skipped", None
    if entry["seq"] <= int(floors.get(stream, 0)):
        return "skipped", None
    if kind == journal.KIND_RECORD:
        outcome, local_rev = object_records.apply_replicated_record(
            stream, body["id"], after=body["after"], fields=body["fields"],
            before_rev=body["before_rev"], after_rev=body["after_rev"],
            base_dir=base_dir, roots=roots)
        if outcome == "diverged":
            return outcome, _divergence(entry, body["id"], body["before_rev"], local_rev)
        if outcome == "applied" and isinstance(body.get("change"), dict):
            try:
                object_record_changes.append_raw_entry(stream, body["change"], base_dir=base_dir)
            except ValueError as exc:
                # The row is stored; only its audit line is missing. Say so.
                import sys

                print(f"[dbbasic] replication: entry {entry['seq']}: the primary's change line "
                      f"for {stream} was not stored ({exc})", file=sys.stderr, flush=True)
        return outcome, None
    if kind == journal.KIND_PRUNE:
        outcome, problem = object_records.apply_replicated_prune(
            stream, [(pair[0], pair[1]) for pair in body["removed"]], base_dir=base_dir,
            roots=roots)
        if outcome == "diverged":
            record_id, expected, local_rev = problem
            return outcome, _divergence(entry, record_id, expected, local_rev)
        return outcome, None
    if kind == journal.KIND_DEVICE_TOKEN:
        outcome, local_rev = object_device_tokens.apply_replicated_token(
            body["token_hash"], body["row"], before_rev=body["before_rev"],
            after_rev=body["after_rev"], compensation="compensates" in body, base_dir=base_dir)
        if outcome == "diverged":
            return outcome, _divergence(
                entry, object_device_tokens.hash_prefix_of(body["token_hash"]),
                body["before_rev"], local_rev)
        return outcome, None
    raise _Rejected(f"entry {entry['seq']}: kind {kind!r} cannot be applied")


def _divergence(entry: dict[str, Any], row_key: str, expected: str,
                local_rev: str) -> dict[str, Any]:
    return {"seq": entry["seq"], "stream": entry["stream"], "id": row_key,
            "kind": entry["kind"], "expected_rev": expected, "local_rev": local_rev,
            "at": _utc(time.time())}


def _record_divergence(base_dir: Path | str, state: dict[str, Any],
                       divergence: dict[str, Any], *,
                       state_name: str = STATE_DIVERGED) -> None:
    """follower.json (state diverged) and one ops-log row. Nothing else is
    written, and the pull stays stopped until request_reseed."""
    state.update(state=state_name, divergence=divergence,
                 last_error=(f"diverged at entry {divergence.get('seq')}"
                             if state_name == STATE_DIVERGED else
                             f"{divergence.get('stream')}: schema differs from the primary's"))
    _save(base_dir, state)
    _ops_event(base_dir, {"event": "follower_diverged",
                          **{("entry_kind" if name == "kind" else name): value
                             for name, value in divergence.items()}})


def _ops_event(base_dir: Path | str, details: dict[str, Any]) -> None:
    """One ops-log row (best effort: follower.json already says it)."""
    try:
        import object_ops_log

        object_ops_log.append_event(object_ops_log.REPLICATION, details, base_dir=base_dir)
    except Exception:  # noqa: BLE001
        pass


# --- the pull ---------------------------------------------------------------------------


class _Stop(Exception):
    """End this pull with ``state`` (and wait ``delay`` before the next)."""

    def __init__(self, state: str, error: str | None, *, delay: float | None = None,
                 count_failure: bool = True) -> None:
        super().__init__(error or state)
        self.state = state
        self.error = error
        self.delay = delay
        self.count_failure = count_failure


def _backoff(failures: int) -> float:
    """1, 2, 4 ... capped at 60 s, less up to a quarter at random (jitter),
    so a fleet that lost its primary does not come back in step."""
    base = min(BACKOFF_CAP_SECONDS, float(2 ** max(0, min(failures, 16) - 1)))
    return base * (1 - random.random() * 0.25)


def _retry_after(answer: Answer, default: float) -> float:
    raw = answer.headers.get("retry-after", "")
    if raw.isdigit():
        return min(BACKOFF_CAP_SECONDS, float(int(raw)))
    return default


def _error_code(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("code", "error"):
            value = payload.get(key)
            if isinstance(value, str):
                return _printable(value, 80)
    return ""


def _printable(text: str, limit: int) -> str:
    """Text from the primary, made safe for a log line or a status field:
    no control character (a newline would let it write a line of its own
    into the daemon's log), at most ``limit`` characters."""
    return _CONTROL_RE.sub("?", text[:limit])


def _refusal(answer: Answer) -> _Stop:
    """What a non-200 answer means for the pull (the contract's tables)."""
    payload = _error_payload(answer)
    code = _error_code(payload)
    if answer.status in (401, 403):
        return _Stop(STATE_UNAUTHORIZED,
                     f"the primary refused the key ({answer.status} {code}); the data is kept",
                     delay=BACKOFF_CAP_SECONDS)
    if answer.status == 429:
        return _Stop("", f"the primary asked to wait ({code})",
                     delay=_retry_after(answer, 1.0), count_failure=False)
    if answer.status == 409 and code == "not_primary":
        named = payload.get("primary") if isinstance(payload, dict) else None
        named = named if isinstance(named, str) else None
        return _Stop(STATE_NOT_PRIMARY,
                     "the configured primary is not the primary"
                     + (f"; it names {_printable(named, 200)}" if named else ""))
    if answer.status in (502, 503, 504):
        return _Stop(STATE_UNREACHABLE, f"the primary is unavailable ({answer.status})")
    return _Stop(STATE_REJECTED, f"the primary answered {answer.status} {code}".strip())


@contextlib.contextmanager
def _pull_lock(base_dir: Path | str) -> Iterator[bool]:
    """One pull at a time per box, across processes (the daemon, a person
    stepping it). Yields False when another holds it. Two pulls at once
    would each write the position, and the older one written last would
    make the next pull replay entries that look like a divergence."""
    directory = journal.replication_dir(base_dir)
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory / PULL_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if fcntl is None:  # pragma: no cover
            yield True
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def pull_once(base_dir: Path | str, *, transport: Transport | None = None,
              now: float | None = None, force: bool = False,
              roots: Iterable[Path] | None = None,
              max_pages: int = MAX_PAGES_PER_PULL) -> dict[str, Any]:
    """One pull: reseed if there is no position, then page through the
    primary's changes until it says there is no more (or ``max_pages``).

    Returns {"state", "applied", "seq", "reseeded", "waited", "busy",
    "more"}; ``more`` is True when ``max_pages`` ran out while the primary
    still said has_more (the daemon's pull pass then asks again). Does
    nothing (``waited``) while the backoff says to wait, unless ``force``;
    nothing (``busy``) while another pull runs; nothing while stopped
    (diverged, schema_mismatch) until request_reseed. Never raises once this
    box is a follower: anything no branch names is ``local_error`` with a
    backoff, saved. Raises ReplicationConfigError when it is not one."""
    settings = follower_settings()
    if settings is None:
        raise journal.ReplicationConfigError(f"this box is not a follower ({FOLLOWER_OF_ENV})")
    moment = time.time() if now is None else now
    try:
        with _pull_lock(base_dir) as mine:
            if not mine:
                state = read_follower_state(base_dir) or {}
                return {"state": state.get("state"), "applied": 0, "seq": state.get("seq"),
                        "reseeded": False, "waited": False, "busy": True, "more": False}
            return _pull_locked(base_dir, settings, transport=transport, now=moment,
                                force=force, roots=roots, max_pages=max_pages)
    except Exception as exc:  # noqa: BLE001 - outside the pages: the box's own state
        state = _load(base_dir, settings.primary)
        summary = {"state": state["state"], "applied": 0, "seq": state["seq"],
                   "reseeded": False, "waited": False, "busy": False, "more": False}
        try:
            return _finish(base_dir, state, summary, _unexpected(exc), moment)
        except Exception:  # noqa: BLE001 - follower.json cannot be written either
            summary["state"] = STATE_LOCAL_ERROR
            return summary


def _unexpected(exc: BaseException) -> _Stop:
    """Anything no other branch names. Only the exception's type is said:
    its text may quote what the primary sent."""
    return _Stop(STATE_LOCAL_ERROR, f"the pull failed unexpectedly ({type(exc).__name__}); "
                 "it is tried again after the backoff")


def _pull_locked(base_dir: Path | str, settings: FollowerSettings, *,
                 transport: Transport | None, now: float | None, force: bool,
                 roots: Iterable[Path] | None, max_pages: int) -> dict[str, Any]:
    moment = time.time() if now is None else now
    role, refusal = adopt_role(base_dir, settings)
    state = _load(base_dir, settings.primary)
    summary = {"state": state["state"], "applied": 0, "seq": state["seq"], "reseeded": False,
               "waited": False, "busy": False, "more": False}
    if refusal is not None:
        if state.get("last_error") != refusal:
            _ops_event(base_dir, {"event": "follower_refused_local_data", "error": refusal})
        state.update(state=STATE_MISCONFIGURED, last_error=refusal)
        _save(base_dir, state)
        summary["state"] = state["state"]
        return summary
    if role.get("role") != journal.ROLE_FOLLOWER:
        state.update(state=STATE_MISCONFIGURED,
                     last_error=f"replication/state.json says this box is {role.get('role')}; "
                                "it keeps that role and does not pull")
        _save(base_dir, state)
        summary["state"] = state["state"]
        return summary
    if state["state"] in STOPPED_STATES:
        return summary
    next_at = state.get("next_attempt_at")
    if not force and isinstance(next_at, (int, float)) and moment < next_at:
        summary["waited"] = True
        return summary
    state["last_attempt_at"] = _utc(moment)
    try:
        key = read_key(settings.key_file)
    except KeyFileError as exc:
        return _finish(base_dir, state, summary, _Stop(STATE_MISCONFIGURED, str(exc),
                                                       delay=BACKOFF_CAP_SECONDS), moment)
    call = transport or http_transport(settings, key)
    stop: _Stop | None = None
    try:
        if (state["seq"] is None or state["state"] == STATE_RESEEDING
                or state.get("reseed_started")):
            _reseed(base_dir, state, settings, call, roots)
            summary["reseeded"] = True
        for _page in range(max_pages):
            more = _pull_page(base_dir, state, settings, call, roots, summary)
            if more == "gone":
                if summary["reseeded"]:
                    raise _Stop(STATE_REJECTED, "the position was gone again straight after "
                                "a reseed")
                state["state"] = STATE_RESEEDING
                state["reseed_started"] = False
                _save(base_dir, state)
                _reseed(base_dir, state, settings, call, roots)
                summary["reseeded"] = True
                continue
            if not more:
                break
        else:
            # max_pages used up with the primary still saying has_more: the
            # caller (the daemon's pull pass) asks again at once.
            summary["more"] = True
    except _Stop as exc:
        stop = exc
    except Unreachable as exc:
        stop = _Stop(STATE_UNREACHABLE, f"the primary could not be reached: {exc}")
    except _Rejected as exc:
        stop = _Stop(STATE_REJECTED, f"the primary's answer was refused: {exc}")
    except OSError as exc:
        # This box's own disk: nothing about the primary. The entry that
        # failed was not counted as applied; the next pull tries it again.
        stop = _Stop(STATE_LOCAL_ERROR, f"a local write failed ({type(exc).__name__}: "
                     f"{exc.strerror or exc})")
    except Exception as exc:  # noqa: BLE001 - a pull never raises; it backs off
        stop = _unexpected(exc)
    if stop is not None and stop.state in STOPPED_STATES and state["state"] == stop.state \
            and state.get("divergence"):
        summary.update(state=state["state"], seq=state["seq"])
        return summary
    return _finish(base_dir, state, summary, stop, moment)


def _finish(base_dir: Path | str, state: dict[str, Any], summary: dict[str, Any],
            stop: _Stop | None, moment: float) -> dict[str, Any]:
    if stop is None:
        state.update(state=STATE_OK, failures=0, next_attempt_at=None, last_error=None,
                     last_ok_at=_utc(time.time()))
        if not summary.get("more"):
            state["caught_up_at"] = state["last_ok_at"]
    else:
        if stop.state:
            # A reseed cut short stays pending (reseed_started): the next pull
            # resumes it whatever the state says now.
            state["state"] = stop.state
        if stop.count_failure:
            state["failures"] = int(state.get("failures") or 0) + 1
        delay = stop.delay if stop.delay is not None else _backoff(state["failures"])
        state["next_attempt_at"] = moment + delay
        state["last_error"] = (stop.error or stop.state)[:ERROR_TEXT_MAX]
    _save(base_dir, state)
    summary.update(state=state["state"], seq=state["seq"])
    return summary


def _pull_page(base_dir: Path | str, state: dict[str, Any], settings: FollowerSettings,
               call: Transport, roots: Iterable[Path] | None,
               summary: dict[str, Any]) -> bool | str:
    """One changes page. True: ask again at once; False: caught up; "gone":
    the position cannot be continued from (410)."""
    seq, chain, epoch = int(state["seq"]), str(state["chain"]), int(state["epoch"])
    query = {"after": str(seq), "epoch": str(epoch), "chain": chain, "limit": str(PAGE_LIMIT)}
    max_bytes = CHANGES_MAX_BYTES
    answer = call("changes", query, max_bytes)
    if answer.status == 200:
        try:
            _prescan(answer.body, max_bytes, PAGE_MAX_TOKENS)
        except _TooBig:
            # Some entry is large: ask for one entry alone, with more room.
            max_bytes = ENTRY_MAX_BYTES
            answer = call("changes", {**query, "limit": "1"}, max_bytes)
    if answer.status == 410:
        return "gone"
    if answer.status == 409:
        payload = _error_payload(answer)
        code = _error_code(payload)
        if code in ("chain_mismatch", "follower_ahead"):
            # The two histories differ. A person decides; no reseed by itself.
            _record_divergence(base_dir, state, {
                "seq": seq, "stream": None, "id": None, "kind": code,
                "expected_rev": None, "local_rev": None, "at": _utc(time.time())})
            raise _Stop(STATE_DIVERGED, code)
    if answer.status != 200:
        raise _refusal(answer)
    page = _json_answer(answer, max_bytes)
    if (not isinstance(page, dict) or page.get("status") != "ok"
            or not isinstance(page.get("entries"), list) or not _is_int(page.get("epoch"))
            or not _is_int(page.get("last_seq")) or not isinstance(page.get("chain"), str)
            or not isinstance(page.get("has_more"), bool)
            or len(page["entries"]) > journal.MAX_READ_LIMIT):
        raise _Rejected("the changes page is not of the documented shape")
    if page["epoch"] != epoch:
        raise _Rejected(f"the page is for epoch {page['epoch']}, the position is {epoch}")
    _check_schemas(base_dir, state, settings, page.get("schemas"), seq, roots)
    if _is_int(page.get("head_seq")):
        state["primary_head_seq"] = page["head_seq"]
    applied_seqs = state.setdefault("applied_seqs", {})
    floors = {name: int(value) for name, value in state["floors"].items()}
    for item in page["entries"]:
        if isinstance(item, dict) and "skip" in item:
            span, digest = item.get("skip"), item.get("hash")
            if (set(item) != {"skip", "hash"} or not isinstance(span, list) or len(span) != 2
                    or not all(_is_int(n) for n in span) or span[0] != seq + 1
                    or span[1] < span[0] or not isinstance(digest, str)
                    or not _HASH_RE.fullmatch(digest)):
                raise _Rejected(f"a skip stub after {seq} is not usable")
            seq, chain = span[1], digest
        else:
            try:
                entry = validate_entry(item, seq=seq, chain=chain, epoch=epoch,
                                       streams=settings.streams)
            except _ChainBroken as exc:
                _record_divergence(base_dir, state, {
                    "seq": seq + 1, "stream": None, "id": None, "kind": "chain",
                    "expected_rev": None, "local_rev": None, "at": _utc(time.time())})
                raise _Stop(STATE_DIVERGED, str(exc)) from None
            outcome, divergence = apply_entry(base_dir, entry, floors=floors,
                                              streams=settings.streams, roots=roots)
            if outcome == "diverged":
                assert divergence is not None
                _record_divergence(base_dir, state, divergence)
                raise _Stop(STATE_DIVERGED, "diverged")
            seq, chain = entry["seq"], journal.line_hash(journal.encode_entry(entry))
            if outcome in ("applied", "present"):
                # The digest pass compares a stream only when nothing was
                # stored for it after the primary's digest was taken.
                applied_seqs[entry["stream"]] = seq
            if outcome == "applied":
                _make_durable(base_dir, entry["stream"])
                summary["applied"] += 1
                state["last_applied_at"] = _utc(time.time())
        # The position after EVERY entry (module docstring).
        state["seq"], state["chain"] = seq, chain
        summary["seq"] = seq
        _save(base_dir, state)
    if page["last_seq"] != seq or (page["entries"] and page["chain"] != chain):
        raise _Rejected("the page's last_seq and chain do not match its entries")
    return bool(page["has_more"])


def _check_schemas(base_dir: Path | str, state: dict[str, Any], settings: FollowerSettings,
                   schemas: Any, seq: int, roots: Iterable[Path] | None) -> None:
    """Every page names the primary's schema fingerprints; each followed
    stream's must be this box's. A difference is recorded like a divergence
    and stops the pull (schema_mismatch) until a person installs the same
    packages and asks for a reseed. A primary that sends none (an older
    one), or None for a stream, is not checked for it."""
    if schemas is None:
        return
    if not isinstance(schemas, dict) or not all(
            isinstance(name, str) and (value is None or (isinstance(value, str) and (
                value == "" or _HASH_RE.fullmatch(value))))
            for name, value in schemas.items()):
        raise _Rejected("the page's schemas are not of the documented shape")
    for stream in sorted(settings.streams):
        theirs = schemas.get(stream)
        if theirs is None:
            continue
        ours = journal.schema_sha256(base_dir, stream, roots=roots)
        if theirs != ours:
            _record_divergence(base_dir, state, {
                "seq": seq, "stream": stream, "id": None, "kind": "schema",
                "expected_rev": theirs, "local_rev": ours, "at": _utc(time.time())},
                state_name=STATE_SCHEMA_MISMATCH)
            raise _Stop(STATE_SCHEMA_MISMATCH,
                        f"{stream}: this box's schema is not the primary's (install the same "
                        "packages, then ask for a reseed)")


def _reseed(base_dir: Path | str, state: dict[str, Any], settings: FollowerSettings,
            call: Transport, roots: Iterable[Path] | None) -> None:
    """Replace every followed collection with the primary's snapshot.

    ``reseeding`` is saved before the first file is replaced, so a crash
    part way resumes the reseed (from the start: each snapshot replaces its
    collection whole). Each collection's floor is its snapshot's seq; the
    position becomes the lowest snapshot's (seq, chain). A schema whose
    fingerprint differs from the primary's stops everything before that
    collection is touched."""
    import object_device_tokens
    import object_records

    if not state.get("reseed_started"):
        state["reseeds"] = int(state.get("reseeds") or 0) + 1
        state["reseed_started"] = True
    state["state"] = STATE_RESEEDING
    _save(base_dir, state)
    taken: dict[str, tuple[int, int, str]] = {}
    for stream in sorted(settings.streams):
        answer = call("snapshot", {"collection": stream}, SNAPSHOT_MAX_BYTES)
        if answer.status == 404:
            code = _error_code(_error_payload(answer))
            if code == "unknown_collection":
                raise _Stop(STATE_RESEEDING, f"{stream} does not exist on the primary yet; "
                            "the reseed waits for it")
            raise _Stop(STATE_MISCONFIGURED, f"{stream} is not replicated by the primary "
                        f"({code or 404})")
        if answer.status == 413:
            raise _Stop(STATE_REJECTED, f"the primary will not send {stream} whole (over "
                        "its snapshot limit); seed it from a backup", delay=BACKOFF_CAP_SECONDS)
        if answer.status != 200:
            raise _refusal(answer)
        snap = _json_answer(answer, SNAPSHOT_MAX_BYTES, SNAPSHOT_MAX_TOKENS)
        epoch, seq, chain, fields, records = _check_snapshot(snap, stream)
        theirs = snap.get("schema_sha256")
        ours = journal.schema_sha256(base_dir, stream, roots=roots)
        if theirs != ours:
            raise _Stop(STATE_SCHEMA_MISMATCH,
                        f"{stream}: this box's schema is not the primary's (install the same "
                        "packages, then ask for a reseed)")
        if stream == journal.DEVICE_TOKENS_STREAM:
            object_device_tokens.replace_replicated_rows(records, base_dir=base_dir)
        else:
            object_records.replace_replicated_collection(stream, fields, records,
                                                         base_dir=base_dir, roots=roots)
        _make_durable(base_dir, stream)
        taken[stream] = (epoch, seq, chain)
    epochs = {value[0] for value in taken.values()}
    if len(epochs) != 1:
        raise _Stop(STATE_RESEEDING, "the primary's epoch changed during the reseed; "
                    "it starts again", delay=0.0, count_failure=False)
    lowest = min(taken.values(), key=lambda value: value[1])
    state.update(epoch=lowest[0], seq=lowest[1], chain=lowest[2],
                 floors={stream: value[1] for stream, value in taken.items()},
                 state=STATE_OK, reseed_started=False, divergence=None, applied_seqs={})
    _save(base_dir, state)


def _check_snapshot(snap: Any, stream: str) -> tuple[int, int, str, list[str], list[dict]]:
    if (not isinstance(snap, dict) or snap.get("status") != "ok"
            or snap.get("collection") != stream or not _is_int(snap.get("epoch"))
            or snap["epoch"] < 1 or not _is_int(snap.get("seq")) or snap["seq"] < 0
            or not isinstance(snap.get("chain"), str) or not isinstance(snap.get("records"), list)
            or not isinstance(snap.get("schema_sha256"), str)
            or snap.get("count") != len(snap["records"])):
        raise _Rejected(f"the snapshot of {stream} is not of the documented shape")
    seq, chain = snap["seq"], snap["chain"]
    if not (_HASH_RE.fullmatch(chain) or (seq == 0 and chain == "")):
        raise _Rejected(f"the snapshot of {stream} carries no usable chain")
    where = f"snapshot of {stream}"
    seen: set[str] = set()
    if stream == journal.DEVICE_TOKENS_STREAM:
        fields: list[str] = []
        for row in snap["records"]:
            token_hash = row.get("token_hash") if isinstance(row, dict) else None
            if not isinstance(token_hash, str) or not _TOKEN_HASH_RE.fullmatch(token_hash):
                raise _Rejected(f"{where}: a row has no token hash")
            _check_token_row(row, where, token_hash)
            if token_hash in seen:
                raise _Rejected(f"{where}: a token hash appears twice")
            seen.add(token_hash)
    else:
        if snap.get("fields") == [] and not snap["records"]:
            fields = ["id"]  # a collection with no records file yet
        else:
            fields = _check_fields(snap.get("fields"), where)
        for row in snap["records"]:
            _check_row(row, where)
            if not set(row) <= set(fields):
                raise _Rejected(f"{where}: a row has a field the snapshot's fields do not name")
            if row["id"] in seen:
                raise _Rejected(f"{where}: an id appears twice")
            seen.add(row["id"])
    return snap["epoch"], seq, chain, fields, snap["records"]


# --- the daemon's passes (phase 5) ------------------------------------------------------
#
# object_daemon runs, on a follower and nothing else: its heartbeat, the pull
# (pull_once, again while ``more``), the digest pass below, the rate-limit
# cleanup, and sync_attention. Every reaction (scheduler, handlers, mail,
# rollups, retention, backups) is the primary's: its results arrive here as
# entries, and running them here too would do each twice.

DIGEST_MAX_BYTES = 1024 * 1024
# How far the digest pass pulls forward to reach the primary's digest.
DIGEST_PULL_PAGES = 20
DIGEST_MAX_TOKENS = 100_000


def _digest_shape(value: Any) -> bool:
    return (isinstance(value, dict) and _is_int(value.get("seq")) and value["seq"] >= 0
            and _is_int(value.get("count")) and value["count"] >= 0
            and isinstance(value.get("hash"), str) and bool(_HASH_RE.fullmatch(value["hash"]))
            and isinstance(value.get("schema_sha256"), str))


def digest_once(base_dir: Path | str, *, transport: Transport | None = None,
                roots: Iterable[Path] | None = None, now: float | None = None) -> dict[str, Any]:
    """One digest pass: ask the primary for its digest of every followed
    stream and compare each one this box can compare.

    A stream is compared only when the copy here is exactly the one the
    primary's digest describes: the primary's ``seq`` for it is at or below
    this box's position (every entry up to it is stored here) and nothing
    was stored here for that stream after it (``applied_seqs``, and the
    snapshot floor). Otherwise it is skipped, and says why: comparing a copy
    one entry behind or ahead would report a divergence that is not there.
    A schema that differs is skipped too (the pull stops on that itself).

    A difference is a divergence (kind ``digest``): follower.json says
    ``diverged`` with both hashes, one ``replication`` ops-log row is
    written, and the pull stays stopped until a reseed is asked for. Nothing
    is overwritten. Runs under the pull lock, so no pull moves the position
    while the copy is read.

    Returns {"state", "busy", "compared", "skipped", "diverged", "error"};
    never raises once this box is a follower. A digest that cannot be had
    (the primary unreachable, an answer that does not check out) changes
    nothing: the pull reports the primary's health, and the next pass tries
    again."""
    settings = follower_settings()
    if settings is None:
        raise journal.ReplicationConfigError(f"this box is not a follower ({FOLLOWER_OF_ENV})")
    moment = time.time() if now is None else now
    result: dict[str, Any] = {"state": None, "busy": False, "compared": [], "skipped": {},
                              "diverged": None, "error": None}
    try:
        with _pull_lock(base_dir) as mine:
            if not mine:
                result["busy"] = True
                return result
            return _digest_locked(base_dir, settings, result, transport=transport,
                                  roots=roots, moment=moment)
    except Exception as exc:  # noqa: BLE001 - a pass never raises
        result["error"] = (f"the digest pass failed ({type(exc).__name__}); "
                           "it is tried again at the next pass")
        return result


def _digest_locked(base_dir: Path | str, settings: FollowerSettings, result: dict[str, Any], *,
                   transport: Transport | None, roots: Iterable[Path] | None,
                   moment: float) -> dict[str, Any]:
    state = _load(base_dir, settings.primary)
    result["state"] = state["state"]
    role = (journal.read_state(base_dir) or {}).get("role")
    if role != journal.ROLE_FOLLOWER or state["state"] != STATE_OK or state["seq"] is None:
        result["error"] = f"not compared: this follower is {state['state']}"
        return result
    try:
        key = read_key(settings.key_file)
    except KeyFileError as exc:
        result["error"] = str(exc)
        return result
    call = transport or http_transport(settings, key)
    streams = sorted(settings.streams)
    try:
        answer = call("digest", {"collections": ",".join(streams)}, DIGEST_MAX_BYTES)
        if answer.status != 200:
            code = _error_code(_error_payload(answer))
            result["error"] = f"the primary answered {answer.status} {code}".strip()
            return result
        payload = _json_answer(answer, DIGEST_MAX_BYTES, DIGEST_MAX_TOKENS)
    except Unreachable as exc:
        result["error"] = f"the primary could not be reached: {exc}"
        return result
    except _Rejected as exc:
        result["error"] = f"the primary's digest was refused: {exc}"
        return result
    collections = payload.get("collections") if isinstance(payload, dict) else None
    if (not isinstance(payload, dict) or payload.get("status") != "ok"
            or not _is_int(payload.get("epoch")) or not isinstance(collections, dict)
            or not all(_digest_shape(collections.get(stream)) for stream in streams)):
        result["error"] = "the primary's digest is not of the documented shape"
        return result
    if payload["epoch"] != state["epoch"]:
        result["error"] = (f"not compared: the primary is at epoch {payload['epoch']}, this "
                           f"follower at {state['epoch']}")
        return result
    newest = max(collections[stream]["seq"] for stream in streams)
    if newest > int(state["seq"]):
        # A digest's seq is the primary's whole-journal head, so any write
        # to any stream since the last pull put every stream "ahead" and a
        # busy primary was never compared. Pull forward to it now, under
        # the lock already held: then each stream not written after the
        # digest was taken (applied_seqs) is exactly the copy it describes.
        pulled = _pull_locked(base_dir, settings, transport=call, now=moment, force=False,
                              roots=roots, max_pages=DIGEST_PULL_PAGES)
        result["pulled"] = pulled.get("applied", 0)
        state = _load(base_dir, settings.primary)
        result["state"] = state["state"]
        if state["state"] != STATE_OK:
            result["error"] = f"not compared: the pull before it ended {state['state']}"
            return result
    cursor = int(state["seq"])
    floors, applied = state.get("floors") or {}, state.get("applied_seqs") or {}
    skipped: dict[str, str] = result["skipped"]
    for stream in streams:
        theirs = collections[stream]
        here = max(int(floors.get(stream, 0) or 0), int(applied.get(stream, 0) or 0))
        if theirs["seq"] > cursor:
            skipped[stream] = f"the primary is at {theirs['seq']}, this follower at {cursor}"
            continue
        if here > theirs["seq"]:
            skipped[stream] = (f"this follower stored entry {here}, after the primary's "
                               f"digest at {theirs['seq']}")
            continue
        if theirs["schema_sha256"] != journal.schema_sha256(base_dir, stream, roots=roots):
            skipped[stream] = "the schema differs (the pull reports it)"
            continue
        ours = journal.stream_digest(base_dir, stream)
        if ours["count"] == theirs["count"] and ours["hash"] == theirs["hash"]:
            result["compared"].append(stream)
            continue
        divergence = {"seq": cursor, "stream": stream, "id": None, "kind": "digest",
                      "expected_rev": theirs["hash"], "local_rev": ours["hash"],
                      "at": _utc(time.time())}
        state["last_digest_at"] = _utc(moment)
        state["last_digest"] = {"compared": list(result["compared"]), "skipped": dict(skipped),
                                "diverged": stream}
        _record_divergence(base_dir, state, divergence)
        result.update(state=state["state"], diverged=divergence)
        return result
    state["last_digest_at"] = _utc(moment)
    state["last_digest"] = {"compared": list(result["compared"]), "skipped": dict(skipped),
                            "diverged": None}
    _save(base_dir, state)
    return result


def admin_status(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any]:
    """What GET /admin/replication answers (and /admin/ops shows on a
    follower): this box's role and epoch and, on a follower, where it is
    against the primary. Admin only: the divergence names a record and two
    revs, the last error may quote the primary.

    Lag is as of the last good pull: ``lag_entries`` is the primary's head
    then minus this box's position; ``lag_seconds`` is 0 when that pull
    caught up, else the seconds since the last pull that did (None if none
    ever has). ``seconds_since_last_ok`` says how old that knowledge is."""
    moment = time.time() if now is None else now
    role_state = journal.read_state(base_dir) or {}
    role = str(role_state.get("role") or journal.ROLE_PRIMARY)
    streams = sorted(journal.settings().collections)
    if not os.environ.get(FOLLOWER_OF_ENV, "").strip():
        bounds = journal.bounds(base_dir)
        return {"role": role, "epoch": bounds["epoch"], "primary": None, "follower": False,
                "collections": streams, "head_seq": bounds["head_seq"],
                "oldest_seq": bounds["oldest_seq"], "journal_bytes": bounds["bytes"]}
    state = read_follower_state(base_dir) or _fresh_state(primary_url())
    seq, head = state.get("seq"), state.get("primary_head_seq")
    lag_entries = (max(0, int(head) - int(seq))
                   if _is_int(head) and _is_int(seq) else None)
    caught_up = _parse_utc(state.get("caught_up_at"))
    if lag_entries == 0 and state.get("state") == STATE_OK:
        lag_seconds: int | None = 0
    else:
        # Not ok (unreachable, diverged ...): the head it last saw is stale,
        # so the lag is how long since it was last caught up, and it grows.
        lag_seconds = None if caught_up is None else max(0, int(moment - caught_up))
    last_ok = _parse_utc(state.get("last_ok_at"))
    next_at = state.get("next_attempt_at")
    name = state.get("state")
    divergence = state.get("divergence") if isinstance(state.get("divergence"), dict) else None
    return {
        "role": role, "epoch": state.get("epoch"), "primary": state.get("primary") or primary_url(),
        "follower": True, "collections": streams, "state": name, "seq": seq,
        "primary_head_seq": head, "lag_entries": lag_entries, "lag_seconds": lag_seconds,
        "seconds_since_last_ok": None if last_ok is None else max(0, int(moment - last_ok)),
        "last_ok_at": state.get("last_ok_at"), "last_applied_at": state.get("last_applied_at"),
        "next_attempt_in": (max(0, int(next_at - moment))
                            if isinstance(next_at, (int, float)) else None),
        "failures": state.get("failures", 0), "reseeds": state.get("reseeds", 0),
        "last_error": state.get("last_error"),
        "divergence": divergence if name == STATE_DIVERGED else None,
        "schema_mismatch": divergence if name == STATE_SCHEMA_MISMATCH else None,
        "last_digest_at": state.get("last_digest_at"), "last_digest": state.get("last_digest"),
    }


ATTENTION_ITEM_ID = "replication_follower"
_ATTENTION_SYNCED: dict[str, str] = {}


def _attention_item(state: Mapping[str, Any] | None) -> dict[str, str] | None:
    """The attention item follower.json calls for, or None (not stopped)."""
    if not state or state.get("state") not in STOPPED_STATES:
        return None
    divergence = state.get("divergence")
    if not isinstance(divergence, dict):
        return None
    where = " ".join(str(part) for part in (divergence.get("stream"), divergence.get("id"))
                     if part)
    if state.get("state") == STATE_SCHEMA_MISMATCH:
        label = "Replication stopped: schema"
        detail = f"{where or 'a collection'}: this box's schema is not the primary's"
    else:
        label = "Replication stopped: diverged"
        detail = (f"{divergence.get('kind')} at entry {divergence.get('seq')}"
                  + (f" ({where})" if where else ""))
    # ``at`` makes a second divergence a second item, never the same one again.
    return {"label": label, "detail": f"{detail}, {divergence.get('at')}"[:200],
            "path": "/admin/replication"}


def sync_attention(base_dir: Path | str) -> str | None:
    """Make the attention item match follower.json: one item while the pull
    is stopped (diverged, schema_mismatch), none otherwise. Writes only
    when that changes (one item per divergence, not one per pass), so a pass
    costs one read of follower.json. Returns "raised", "cleared" or None.

    The item is a row in attention_counts with no attention source, which
    object_attention shows to admins only. Never raises: follower.json and
    the ops log already hold the divergence; this is the third place."""
    try:
        import object_attention

        item = _attention_item(read_follower_state(base_dir))
        signature = json.dumps(item, sort_keys=True)
        key = str(follower_path(base_dir))
        if _ATTENTION_SYNCED.get(key) == signature:
            return None
        if item is None:
            changed = object_attention.remove_system_item(ATTENTION_ITEM_ID, base_dir=base_dir)
            _ATTENTION_SYNCED[key] = signature
            return "cleared" if changed else None
        written = object_attention.put_system_item(ATTENTION_ITEM_ID, base_dir=base_dir, **item)
        if written == object_attention.SYSTEM_ITEM_ABSENT:
            # No attention_counts here (app-nav not installed): not cached,
            # so the item appears once it is.
            return None
        _ATTENTION_SYNCED[key] = signature
        return "raised" if written == object_attention.SYSTEM_ITEM_WRITTEN else None
    except Exception:  # noqa: BLE001 - the third place; the other two hold it
        return None


# --- which role the daemon (and the server) act in --------------------------------------
#
# The environment says what this box should be; replication/state.json says
# what it is. A daemon that trusted the environment alone ran every reaction
# on a box whose state.json said follower (DBBASIC_FOLLOWER_OF set for the
# server only): the scheduler, handlers, rollups and the mail outbox, whose
# write-back the journal then refused, so the same mail went out every poll.
# Both are read, and a disagreement runs no reaction.

MODE_PRIMARY = "primary"
MODE_FOLLOWER = "follower"
MODE_HELD = "held"
ROLE_UNREADABLE = "unreadable"
_ROLE_CACHE: dict[str, tuple[tuple[int, int, int] | None, str | None]] = {}


def stored_role(base_dir: Path | str) -> str | None:
    """The role replication/state.json names, None when there is no state
    file (a primary that has written nothing), or ROLE_UNREADABLE. One stat
    per call; the file is read again only when it changed."""
    path = journal.replication_dir(base_dir) / journal.STATE_FILE
    try:
        info = os.stat(path)
        signature: tuple[int, int, int] | None = (info.st_mtime_ns, info.st_size, info.st_ino)
    except FileNotFoundError:
        signature = None
    except OSError:
        return ROLE_UNREADABLE
    cached = _ROLE_CACHE.get(str(path))
    if cached is not None and cached[0] == signature:
        return cached[1]
    if signature is None:
        role = None
    else:
        try:
            state = journal.read_state(base_dir)
            role = str(state.get("role") or ROLE_UNREADABLE) if state else None
        except Exception:  # noqa: BLE001 - fail closed: not known to be a primary
            role = ROLE_UNREADABLE
    _ROLE_CACHE[str(path)] = (signature, role)
    return role


def daemon_mode(base_dir: Path | str, *,
                follower_env: bool | None = None) -> tuple[str, str | None]:
    """(MODE_PRIMARY | MODE_FOLLOWER | MODE_HELD, why). Held means: run no
    reaction and no pull, because the environment and state.json disagree.
    With replication off nothing is read: primary, as always.

    DBBASIC_FOLLOWER_OF set: follower, unless state.json names a role
    other than follower that the pull cannot take over (an empty primary's
    state is adopted by the first pull; anything else ends the pull
    ``misconfigured``, which is no reaction either). Unset: primary only
    while state.json says primary (or does not exist).

    With replication off the stored role is read too (one stat; there is
    no file on a box that never replicated): a follower, fenced or
    unreadable state with the flag off is held, since running as a primary
    there would write the followed collections unjournalled and rerun
    every reaction. ``leave`` is the way out."""
    if not journal.enabled():
        role = stored_role(base_dir)
        if role in (None, journal.ROLE_PRIMARY):
            return MODE_PRIMARY, None
        return MODE_HELD, (f"replication/state.json says this box is {role} but replication "
                           f"is off ({journal.ENABLE_ENV}); {LEAVE_HINT}")
    env = configured() if follower_env is None else follower_env
    role = stored_role(base_dir)
    if env:
        if role in (None, journal.ROLE_FOLLOWER):
            return MODE_FOLLOWER, None
        if role == journal.ROLE_PRIMARY and journal.bounds(base_dir)["head_seq"] == 0:
            return MODE_FOLLOWER, None  # the first pull adopts an empty primary
        if role == journal.ROLE_PRIMARY:
            return MODE_HELD, (f"{FOLLOWER_OF_ENV} is set but replication/state.json says "
                               "this box is a primary with entries of its own")
        return MODE_HELD, (f"{FOLLOWER_OF_ENV} is set but replication/state.json says this "
                           f"box is {role}")
    if role in (None, journal.ROLE_PRIMARY):
        return MODE_PRIMARY, None
    return MODE_HELD, (f"replication/state.json says this box is {role} but "
                       f"{FOLLOWER_OF_ENV} is not set")


def role_conflict(base_dir: Path | str) -> str | None:
    """At start (the server and the daemon): why this process must not run,
    or None. Fail closed both ways:

    * state.json says follower (or fenced, or cannot be read) and
      DBBASIC_FOLLOWER_OF is not set: run as a primary, this box would take
      writes and run every reaction its primary already ran;
    * DBBASIC_FOLLOWER_OF is set and state.json names a role it cannot take
      (a primary that has written entries, a fenced box): a promoted box
      whose environment still says follower must not quietly stop taking
      writes, nor pull from its old primary. Unset the variable after a
      promotion (phase 6 says so in its runbook).

    * replication is off and state.json says follower, fenced or cannot be
      read: the flag does not make a follower a primary; ``leave`` does.

    May write state.json (adopt_role, as the server always has at start).
    Raises ReplicationConfigError for settings that do not parse."""
    if not journal.enabled():
        role = stored_role(base_dir)
        if role in (None, journal.ROLE_PRIMARY):
            return None
        return (f"{journal.replication_dir(base_dir) / journal.STATE_FILE} says this box is "
                f"{role}, but replication is off ({journal.ENABLE_ENV}): as a primary it would "
                "write its followed collections unjournalled and rerun every reaction. Turn "
                f"replication back on with the follower settings, or {LEAVE_HINT}")
    settings = follower_settings()
    if settings is not None:
        role = stored_role(base_dir)
        # A primary that has written nothing may become a follower (the
        # first pull adopts it); one that has, or any other role, may not.
        if role not in (None, journal.ROLE_FOLLOWER) and (
                role != journal.ROLE_PRIMARY or journal.bounds(base_dir)["head_seq"] > 0):
            return (f"{FOLLOWER_OF_ENV} is set, but replication/state.json says this box is "
                    f"{role}" + (" and has written entries of its own"
                                 if role == journal.ROLE_PRIMARY else "")
                    + f"; it does not follow again. Unset {FOLLOWER_OF_ENV} (a promoted box), "
                    "or move this box's data away to make it a new follower")
        adopt_role(base_dir, settings)
        return None
    role = stored_role(base_dir)
    if role not in (None, journal.ROLE_PRIMARY):
        return (f"replication/state.json says this box is {role}, but {FOLLOWER_OF_ENV} is "
                f"not set: as a primary it would take writes and run every reaction its "
                f"primary already ran. Set {FOLLOWER_OF_ENV} and {FOLLOWER_KEY_FILE_ENV} to "
                "the primary it follows")
    return None



# --- leaving replication ------------------------------------------------------------------
#
# The only way a follower (or fenced) box becomes a standalone primary, and
# never implicit: a person runs it, with the server and daemon stopped. It is
# not promotion (phase 6): nothing is fenced and no other box is told.

LEAVE_HINT = ("to make this box a standalone primary, stop its server and daemon and run "
              "`python -m object_replication leave --base-dir <data dir> --yes`")
# A daemon beats at most every DAEMON_HEARTBEAT_EVERY (30 s): a heartbeat
# younger than this means one may be running.
LEAVE_QUIET_SECONDS = 60


class LeaveRefused(Exception):
    """leave_replication would not run; the text says why."""


def leave_replication(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any]:
    """Make this box a standalone primary: state.json's role becomes
    primary with no primary named, in a new epoch (journal.bump_epoch, so a
    follower of this box can never mistake its entries for the old
    primary's), and one ``left_replication`` ops-log row.

    Refused (LeaveRefused) when there is no state to leave or it is already
    a primary, and while a process seems to hold the data: the pull lock is
    held (a pull or digest pass runs), or the daemon's heartbeat is younger
    than LEAVE_QUIET_SECONDS. A server is not detected (it holds no lock
    between requests): stop it first, as the command says."""
    import object_daemon_status

    moment = time.time() if now is None else now
    before = stored_role(base_dir)
    if before is None or before == journal.ROLE_PRIMARY:
        raise LeaveRefused(f"this box is {before or 'not replicating'}; there is nothing to leave")
    heartbeat = Path(base_dir) / object_daemon_status.DAEMON_HEARTBEAT_NAME
    try:
        age = moment - heartbeat.stat().st_mtime
    except OSError:
        age = None
    if age is not None and age < LEAVE_QUIET_SECONDS:
        raise LeaveRefused(f"a daemon beat {int(age)}s ago; stop it (and the server) and try "
                           f"again once {LEAVE_QUIET_SECONDS}s have passed")
    with _pull_lock(base_dir) as mine:
        if not mine:
            raise LeaveRefused("a pull or digest pass is running on this box; stop the daemon")
        state = journal.leave_to_primary(base_dir)
        marker = journal.bump_epoch(base_dir, "left replication")
    _ops_event(base_dir, {"event": "left_replication", "role_before": before,
                          "epoch": marker.get("epoch")})
    _ROLE_CACHE.clear()
    return {"role": state["role"], "role_before": before, "epoch": marker.get("epoch")}


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m object_replication")
    commands = parser.add_subparsers(dest="command", required=True)
    leave = commands.add_parser(
        "leave", help="leave replication: make this box a standalone primary (not promotion)")
    leave.add_argument("--base-dir", required=True, help="the box's data directory")
    leave.add_argument("--yes", action="store_true",
                       help="do it (without it, only say what would happen)")
    args = parser.parse_args(argv)
    role = stored_role(args.base_dir)
    if not args.yes:
        print(f"{args.base_dir} is {role or 'not replicating'}. With --yes it leaves "
              "replication: it becomes a standalone primary in a new epoch, its followed "
              "collections take writes again, and it follows no one. Stop its server and "
              "daemon first.")
        return 1
    try:
        result = leave_replication(args.base_dir)
    except (LeaveRefused, journal.ReplicationError) as exc:
        print(f"leave refused: {exc}", file=sys.stderr)
        return 2
    print(f"left replication: was {result['role_before']}, now a primary in epoch "
          f"{result['epoch']}. Unset {FOLLOWER_OF_ENV} before starting it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
