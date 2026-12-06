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
            "last_digest_at": None, "last_digest": None,
            # Phase 6: the entry being stored, named before it is (promote).
            "pending": None}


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
        if journal.is_replicated(journal.DEVICE_TOKENS_STREAM):
            # Not a follower by the environment: the store is live only
            # while state.json says primary. A fenced box's copy no longer
            # learns of revocations made on the new primary.
            role = stored_role(base_dir)
            if role not in (None, journal.ROLE_PRIMARY):
                return f"this box is {role}; device tokens authenticate on the primary"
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
             max_bytes: int, connections: _Connections, *,
             timeout: float = REQUEST_TIMEOUT_SECONDS) -> Answer:
    late = f"the answer took longer than {REQUEST_DEADLINE_SECONDS:g}s"
    try:
        response = opener.open(req, timeout=timeout)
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
    if role.get("rejoined_to") and role["rejoined_to"] != settings.primary:
        # rejoin named another primary; this process still has the old
        # setting. No pull (it would send the new key to the old box, or
        # take the old box's entries), no backoff: a restart with the new
        # setting pulls at once.
        summary["state"] = STATE_MISCONFIGURED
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
    items = page["entries"]
    try:
        for index, item in enumerate(items):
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
                if _pending_seq(state) != entry["seq"]:
                    # The entry about to be stored is named on disk first, so a
                    # promotion after a crash here can tell whether it was.
                    state["pending"] = _pending_of(item)
                    _save(base_dir, state)
                # An entry of a batch is noted (with what it removes) before it
                # is stored, so a promotion that finds the batch cut short can
                # undo the part that was stored.
                _note_batch_entry(base_dir, entry, seq, chain, floors)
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
            # The position after EVERY entry (module docstring), and the entry
            # that comes next when this page holds it (``pending``: one save per
            # entry still names both).
            state["seq"], state["chain"] = seq, chain
            following = items[index + 1] if index + 1 < len(items) else None
            state["pending"] = (_pending_of(following) if isinstance(following, dict)
                                and "skip" not in following else None)
            summary["seq"] = seq
            _save(base_dir, state)
            _close_batch_at(base_dir, seq)
    finally:
        # The notes this page appended, made durable once (not per entry).
        _flush_open_batch(base_dir)
    if page["last_seq"] != seq or (page["entries"] and page["chain"] != chain):
        raise _Rejected("the page's last_seq and chain do not match its entries")
    return bool(page["has_more"])


# --- the open batch: a batch is promoted whole or not at all -------------------------------
#
# One write on the primary can be several entries (a token rotation, a
# multi-row import or seed, a prune in chunks): ``body.part`` = [index,
# count]. A follower stores them one by one, so it can stop (its primary
# lost) holding only the first few. Promoting it there would keep half a
# write: a rotation's revoke without its new token locks the device out.
# So, while a batch is open, each entry is noted in replication/
# open-batch.jsonl before it is stored, with the rows a prune entry removes
# (which the entry does not carry), and the note is dropped once the
# batch's last entry is stored. A promotion that finds the position inside
# an open batch undoes the noted entries it stored, newest first, and starts
# the new epoch before the batch: the old primary's set-aside then holds the
# whole of it.

OPEN_BATCH_FILE = "open-batch.jsonl"


def _open_batch_path(base_dir: Path | str) -> Path:
    return journal.replication_dir(base_dir) / OPEN_BATCH_FILE


def _read_open_batch(base_dir: Path | str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    header, records, _good = _parse_open_batch(_open_batch_path(base_dir))
    return header, records


def _parse_open_batch(path: Path) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
    """The header, the records, and how many bytes of the file they fill
    (less than its size when its last line is torn)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, [], 0
    records: list[dict[str, Any]] = []
    header = None
    good = 0
    # The piece after the last newline is a torn line (or nothing): the
    # entry it noted was not stored.
    for line in raw.split(b"\n")[:-1]:
        try:
            item = json.loads(line) if line.strip() else None
        except ValueError:
            break  # a torn last line: the entry it noted was not stored
        if item is not None:
            if header is None:
                header = item
            else:
                records.append(item)
        good += len(line) + 1
    return header, records, good


# What this process knows of each open-batch note (keyed by its path), so
# noting an entry costs one append, not a read of the whole note: a 50,000
# row seed is one batch. The view is checked against the file's identity and
# size on every use, and read again when they differ (another process, a
# reseed, an operator).
_OPEN_BATCHES: dict[str, dict[str, Any]] = {}


def _open_batch_view(base_dir: Path | str) -> tuple[Path, dict[str, Any] | None]:
    path = _open_batch_path(base_dir)
    key = str(path)
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        _OPEN_BATCHES.pop(key, None)
        return path, None
    view = _OPEN_BATCHES.get(key)
    if view is None or view["file"] != (stat.st_dev, stat.st_ino) or view["size"] != stat.st_size:
        header, records, good = _parse_open_batch(path)
        if header is None:
            _drop_open_batch(base_dir)
            return path, None
        if good != stat.st_size:
            # Cut the torn line off, so the next note starts a line of its own.
            os.truncate(path, good)
        view = {"file": (stat.st_dev, stat.st_ino), "size": good, "header": header,
                "seq": int(records[-1]["entry"]["seq"]) if records else None, "dirty": False}
        _OPEN_BATCHES[key] = view
    return path, view


def _drop_open_batch(base_dir: Path | str) -> None:
    path = _open_batch_path(base_dir)
    _OPEN_BATCHES.pop(str(path), None)
    path.unlink(missing_ok=True)


def _write_open_batch(base_dir: Path | str, lines: list[dict[str, Any]], *,
                      append: bool) -> int:
    """Write the note's lines; a new note (not ``append``) is made durable at
    once, an appended line by ``_flush_open_batch``. Returns the bytes written."""
    path = _open_batch_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = b"".join(json.dumps(item, sort_keys=True).encode("utf-8") + b"\n"
                       for item in lines)
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(path, flags, 0o600)
    try:
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view):]
        if not append:
            os.fsync(fd)
    finally:
        os.close(fd)
    if not append:
        _fsync_directory(path.parent)
    return len(payload)


def _flush_open_batch(base_dir: Path | str) -> None:
    """Make the lines appended to the note durable: once per page. A crash of
    the process loses nothing written; a crash of the machine can lose the
    last lines, and a promotion then finds the note short and refuses
    (``split_batch``) rather than undo less than was stored."""
    path = _open_batch_path(base_dir)
    view = _OPEN_BATCHES.get(str(path))
    if view is None or not view["dirty"]:
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        _OPEN_BATCHES.pop(str(path), None)
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    view["dirty"] = False


def _rows_removed_by(base_dir: Path | str, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows a prune entry is about to remove, as stored here."""
    import object_records

    if entry["kind"] != journal.KIND_PRUNE:
        return []
    stream, body = entry["stream"], entry["body"]
    path = object_records.collection_records_file(stream, base_dir=base_dir)
    rows = []
    for record_id, _rev in body.get("removed") or []:
        fields, exists, row, *_rest = object_records._fast_record_lookup(
            stream, path, str(record_id), need_row=True)
        if exists and row is not None:
            rows.append({"id": str(record_id), "fields": list(fields),
                         "row": object_records._project_record(row, list(fields))})
    return rows


def _note_batch_entry(base_dir: Path | str, entry: dict[str, Any], prev_seq: int,
                      prev_chain: str, floors: Mapping[str, int]) -> None:
    first, last = journal.batch_span(entry)
    if (first == last or entry["kind"] in (journal.KIND_EPOCH, journal.KIND_SETTLED)
            or entry["seq"] <= int(floors.get(entry["stream"], 0))):
        # Not part of a batch this box stores. A batch's seqs are contiguous,
        # so one still open here was cut short on the primary (which undoes
        # it there by itself, with entries that follow).
        if _OPEN_BATCHES.get(str(_open_batch_path(base_dir))) is not None \
                or _open_batch_path(base_dir).exists():
            _drop_open_batch(base_dir)
        return
    path, view = _open_batch_view(base_dir)
    header = view["header"] if view else None
    noted = view["seq"] if view else None
    if header is not None and header.get("first") == first and noted == entry["seq"]:
        return  # noted before a crash; pulled again
    record = {"entry": entry, "rows": _rows_removed_by(base_dir, entry)}
    if view is None or header is None or header.get("first") != first \
            or noted != entry["seq"] - 1:
        header = {"first": first, "last": last, "prev_seq": prev_seq, "prev_chain": prev_chain,
                  "whole": entry["seq"] == first}
        size = _write_open_batch(base_dir, [header, record], append=False)
        stat = os.stat(path)
        _OPEN_BATCHES[str(path)] = {"file": (stat.st_dev, stat.st_ino), "size": size,
                                    "header": header, "seq": entry["seq"], "dirty": False}
    else:
        view["size"] += _write_open_batch(base_dir, [record], append=True)
        view["seq"], view["dirty"] = entry["seq"], True


def _close_batch_at(base_dir: Path | str, seq: int) -> None:
    view = _OPEN_BATCHES.get(str(_open_batch_path(base_dir)))
    if view is None:
        _path, view = _open_batch_view(base_dir)
        if view is None:
            return
    if seq >= int(view["header"].get("last") or 0):
        _drop_open_batch(base_dir)


def _inverse_entries(record: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What undoes one noted entry on this box."""
    import object_device_tokens
    import object_records

    entry = record["entry"]
    kind, stream, body, seq = entry["kind"], entry["stream"], entry["body"], entry["seq"]
    if kind == journal.KIND_RECORD:
        return [{"kind": kind, "stream": stream, "seq": seq,
                 "body": journal.compensating_body(body, seq)}]
    if kind == journal.KIND_DEVICE_TOKEN:
        return [{"kind": kind, "stream": stream, "seq": seq,
                 "body": object_device_tokens._compensating_body(body, seq)}]
    if kind == journal.KIND_PRUNE:
        return [{"kind": journal.KIND_RECORD, "stream": stream, "seq": seq,
                 "body": object_records._prune_undo_body(row["id"], row["row"], row["fields"],
                                                          seq)}
                for row in record.get("rows") or []]
    return []


def _undo_open_batch(base_dir: Path | str, fstate: dict[str, Any], seq: int, chain: str,
                     streams: frozenset[str], *, force: bool) -> tuple[int, str, int]:
    """Promotion inside an open batch: undo the part stored, newest first,
    and return the position before the batch (seq, chain, entries undone).
    Outside one: the note is dropped and the position is unchanged. Refused
    (``split_batch``) when the part cannot be undone, unless ``force``: then
    the promotion keeps it, and the old primary's set-aside says the fork
    splits a batch."""
    header, records = _read_open_batch(base_dir)
    if header is None:
        return seq, chain, 0
    first, last = int(header.get("first") or 0), int(header.get("last") or 0)
    if not first <= seq < last:
        _drop_open_batch(base_dir)
        return seq, chain, 0
    stored = [record for record in records if int(record["entry"]["seq"]) <= seq]
    problem = None
    if not header.get("whole") or len(stored) != seq - first + 1:
        problem = (f"the pull stopped inside batch {first}..{last} and this box did not note "
                   "all of the part it stored")
    else:
        for record in reversed(stored):
            for inverse in _inverse_entries(record):
                outcome, _divergence = apply_entry(base_dir, inverse, floors={}, streams=streams)
                if outcome == "diverged":
                    problem = (f"entry {record['entry']['seq']} of batch {first}..{last} could "
                               "not be undone: its row changed since")
                    break
            if problem:
                break
    if problem is not None:
        if not force:
            raise PromotionRefused("split_batch", problem + ". Look first; promote with force "
                                   "to keep the part stored (the old primary's set-aside then "
                                   "says the batch was split)")
        return seq, chain, 0
    prev_seq, prev_chain = int(header["prev_seq"]), str(header["prev_chain"])
    fstate.update(seq=prev_seq, chain=prev_chain, pending=None)
    _save(base_dir, fstate)
    _drop_open_batch(base_dir)
    return prev_seq, prev_chain, len(stored)


# The entry being stored is kept in follower.json whole (a promotion checks
# it against the rows), unless it is larger than this: then only its seq, and
# a promotion that finds it cannot decide without ``force``.
PENDING_MAX_BYTES = 256 * 1024


def _pending_seq(state: Mapping[str, Any]) -> int | None:
    pending = state.get("pending")
    return pending.get("seq") if isinstance(pending, dict) else None


def _pending_of(item: dict[str, Any]) -> dict[str, Any]:
    if len(json.dumps(item, ensure_ascii=False)) > PENDING_MAX_BYTES:
        return {"seq": item.get("seq"), "oversize": True}
    return item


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
                 state=STATE_OK, reseed_started=False, divergence=None, applied_seqs={},
                 pending=None)
    _save(base_dir, state)
    _drop_open_batch(base_dir)  # the snapshots replaced every row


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
        answer = {"role": role, "epoch": bounds["epoch"], "primary": None, "follower": False,
                  "collections": streams, "head_seq": bounds["head_seq"],
                  "oldest_seq": bounds["oldest_seq"], "journal_bytes": bounds["bytes"],
                  "epoch_started_after_seq": role_state.get("epoch_started_after_seq")}
        if role == journal.ROLE_FENCED:
            answer.update(fenced_by=role_state.get("fenced_by"),
                          set_aside=role_state.get("set_aside"))
        if isinstance(role_state.get("promotion"), dict):
            answer["promotion"] = role_state["promotion"]
        if role == journal.ROLE_PRIMARY:
            answer["split_primary"] = read_split(base_dir)
            answer["no_peers_warning"] = no_peers_warning(base_dir)
        if role in (journal.ROLE_PRIMARY, journal.ROLE_FENCED):
            answer["probe"] = probe_status(base_dir)
            answer["row_reactions"] = (journal.ROW_REACTIONS_HELD
                                       if journal.row_reactions_held(role_state)
                                       else journal.ROW_REACTIONS_RUNNING)
        return answer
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


def held_for_newer_primary(base_dir: Path | str) -> bool:
    """A primary whose writes are held by a newer primary's answer
    (journal.hold_for_newer_primary). Callers that treat "not the primary"
    as "no write" treat this the same. Reads only; never raises."""
    if stored_role(base_dir) != journal.ROLE_PRIMARY:
        return False
    try:
        return journal.held_for_newer_primary(journal.read_state(base_dir))
    except Exception:  # noqa: BLE001 - fail closed: not known to be free
        return True


def not_primary_here(base_dir: Path | str) -> str | None:
    """Why state.json says this box is not the primary, or None when it is
    (or never replicated): "role:<role>" for a follower or fenced box,
    "unreadable" for a state file that cannot be read, "newer_primary" for a
    primary held by a newer one.

    One predicate for the HTTP restore route and the command-line restore, so
    the two cannot drift again (the command line once refused only the fenced
    role and a follower or an unreadable state still pruned files). It only
    reads: no lock, no lock file, no ops event, so a refused restore leaves
    every file as it was. It does not ask whether replication is switched on:
    each caller says that itself."""
    try:
        state = journal.peek_state(base_dir)
    except journal.JournalCorruptError:
        return "unreadable"
    if state is None:
        return None
    if state["role"] != journal.ROLE_PRIMARY:
        return f"role:{state['role']}"
    return "newer_primary" if journal.held_for_newer_primary(state) else None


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


def _state_file(base_dir: Path | str) -> Path:
    return journal.replication_dir(base_dir) / journal.STATE_FILE


def unreadable_hint(base_dir: Path | str) -> str:
    """What to do when state.json cannot be read (ledger repl-5): `leave`
    cannot read it either, so the step is a person's, by hand."""
    return (f"{_state_file(base_dir)} cannot be read, so nothing can tell this box's role or "
            "epoch (and `leave` cannot read it either). Stop the server and daemon and repair "
            'the file by hand: it is JSON {"format": 1, "role": "primary" | "follower" | '
            '"fenced", "epoch": N, "epoch_started_after_seq": S}, a follower adding "primary": '
            f'"<its primary\'s URL>". N is the epoch of the newest entry in '
            f"{journal.journal_dir(base_dir)} and S the started_after_seq of the newest entry of "
            "kind \"epoch\" (0 when there is none; a follower with no journal: N 1, S 0). Never "
            "lower an epoch. Then start the box again")


def _state_or_empty(base_dir: Path | str) -> dict[str, Any]:
    try:
        return journal.read_state(base_dir) or {}
    except Exception:  # noqa: BLE001 - the caller already knows the role
        return {}


def _promotion_hint(base_dir: Path | str, state: Mapping[str, Any]) -> str:
    epoch = int(state.get("epoch") or 2)
    return (f"the promotion of this box to primary of epoch {epoch} did not finish (its reaction "
            "cursors are not set yet), so it takes no write and runs no reaction. Run `python -m "
            f"object_replication promote --base-dir {_data_hint(base_dir)} --expected-epoch "
            f"{epoch - 1} --primary-is-stopped` again: it finishes")


def _fenced_hint(base_dir: Path | str, state: Mapping[str, Any]) -> str:
    fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
    aside = state.get("set_aside") if isinstance(state.get("set_aside"), dict) else {}
    url = fenced_by.get("primary") or "<the new primary>"
    where = aside.get("file") or "nothing (no unreplicated write)"
    return (f"this box is fenced: {url} is the primary since epoch {fenced_by.get('epoch')}, and "
            f"this box's unreplicated writes are set aside in {where}. It takes no write and "
            "runs no reaction. To make it a follower of the new primary: run `python -m "
            f"object_replication rejoin --base-dir {_data_hint(base_dir)} --primary {url}`, set "
            f"{FOLLOWER_OF_ENV}={url} and {FOLLOWER_KEY_FILE_ENV} (a key {url} issued), then "
            "start it")


def _rejoin_unfinished_hint(base_dir: Path | str, state: Mapping[str, Any]) -> str:
    return (f"the rejoin of this box did not finish (its old journal is not yet retired). Run "
            f"`python -m object_replication rejoin --base-dir {_data_hint(base_dir)} --primary "
            f"{state.get('primary')}` again: it finishes")


def _promoted_with_follower_env_hint(state: Mapping[str, Any]) -> str:
    return (f"this box was promoted to primary of epoch {state.get('epoch')}, but "
            f"{FOLLOWER_OF_ENV} is still set: it would neither take writes nor pull. Unset "
            f"{FOLLOWER_OF_ENV} and {FOLLOWER_KEY_FILE_ENV} for its server and daemon, then "
            "start them again")


def daemon_mode(base_dir: Path | str, *,
                follower_env: bool | None = None) -> tuple[str, str | None]:
    """(MODE_PRIMARY | MODE_FOLLOWER | MODE_HELD, why). Held means: run no
    reaction and no pull, because the environment and state.json disagree
    (or a promotion or rejoin is part way). With replication off and no
    state file nothing is read beyond one stat: primary, as always.

    DBBASIC_FOLLOWER_OF set: follower, unless state.json names a role
    other than follower that the pull cannot take over (an empty primary's
    state is adopted by the first pull; anything else ends the pull
    ``misconfigured``, which is no reaction either). Unset: primary only
    while state.json says primary (or does not exist) and no promotion is
    part way.

    With replication off the stored role is read too (one stat; there is
    no file on a box that never replicated): a follower, fenced or
    unreadable state with the flag off is held, since running as a primary
    there would write the followed collections unjournalled and rerun
    every reaction. ``leave`` is the way out."""
    role = stored_role(base_dir)
    if role == ROLE_UNREADABLE:
        return MODE_HELD, unreadable_hint(base_dir)
    state = _state_or_empty(base_dir) if role is not None else {}
    if role == journal.ROLE_PRIMARY and journal.promotion_incomplete(state):
        return MODE_HELD, _promotion_hint(base_dir, state)
    if role == journal.ROLE_FOLLOWER and state.get("retire_journal"):
        return MODE_HELD, _rejoin_unfinished_hint(base_dir, state)
    if not journal.enabled():
        if role in (None, journal.ROLE_PRIMARY):
            return MODE_PRIMARY, None
        if role == journal.ROLE_FENCED:
            return MODE_HELD, (f"replication is off ({journal.ENABLE_ENV}), but "
                               + _fenced_hint(base_dir, state))
        return MODE_HELD, (f"replication/state.json says this box is {role} but replication "
                           f"is off ({journal.ENABLE_ENV}); {LEAVE_HINT}")
    env = configured() if follower_env is None else follower_env
    if env:
        if role in (None, journal.ROLE_FOLLOWER):
            return MODE_FOLLOWER, None
        if role == journal.ROLE_PRIMARY and journal.bounds(base_dir)["head_seq"] == 0:
            return MODE_FOLLOWER, None  # the first pull adopts an empty primary
        if role == journal.ROLE_PRIMARY and state.get("epoch_reason") == journal.PROMOTE_REASON:
            return MODE_HELD, _promoted_with_follower_env_hint(state)
        if role == journal.ROLE_PRIMARY:
            return MODE_HELD, (f"{FOLLOWER_OF_ENV} is set but replication/state.json says "
                               "this box is a primary with entries of its own")
        if role == journal.ROLE_FENCED:
            return MODE_HELD, _fenced_hint(base_dir, state)
        return MODE_HELD, (f"{FOLLOWER_OF_ENV} is set but replication/state.json says this "
                           f"box is {role}")
    if role in (None, journal.ROLE_PRIMARY):
        return MODE_PRIMARY, None
    if role == journal.ROLE_FENCED:
        return MODE_HELD, _fenced_hint(base_dir, state)
    return MODE_HELD, (f"replication/state.json says this box is {role} but "
                       f"{FOLLOWER_OF_ENV} is not set")


def role_conflict(base_dir: Path | str) -> str | None:
    """At start (the server and the daemon): why this process must not run,
    or None. state.json decides the role; an environment that disagrees
    refuses the start rather than overriding it. Fail closed both ways:

    * state.json says follower (or fenced) and DBBASIC_FOLLOWER_OF is not
      set: run as a primary, this box would take writes and run every
      reaction its primary already ran;
    * DBBASIC_FOLLOWER_OF is set and state.json names a role it cannot take
      (a primary that has written entries, a promoted box, a fenced box): a
      promoted box whose environment still says follower must not quietly
      stop taking writes, nor pull from its old primary;
    * a promotion or a rejoin that stopped part way: run it again first;
    * state.json cannot be read: it is repaired by hand (unreadable_hint);
    * replication is off and state.json says follower or fenced: the flag
      does not make a follower a primary; ``leave`` does.

    A fenced box with no follower settings starts read-only (its daemon
    holds); it becomes a follower only through ``rejoin``.

    Each refusal says exactly what to change. May write state.json
    (adopt_role, as the server always has at start). Raises
    ReplicationConfigError for settings that do not parse."""
    role = stored_role(base_dir)
    if role == ROLE_UNREADABLE:
        return unreadable_hint(base_dir)
    state = _state_or_empty(base_dir) if role is not None else {}
    if role == journal.ROLE_PRIMARY and journal.promotion_incomplete(state):
        return _promotion_hint(base_dir, state)
    if role == journal.ROLE_FOLLOWER and state.get("retire_journal"):
        return _rejoin_unfinished_hint(base_dir, state)
    pinned = state.get("rejoined_to") if role == journal.ROLE_FOLLOWER else None
    if pinned and journal.enabled():
        settings = follower_settings()
        if settings is None or settings.primary != pinned:
            return (f"this box was rejoined to {pinned} (replication/state.json), but "
                    f"{FOLLOWER_OF_ENV} is "
                    + (f"{settings.primary}" if settings is not None else "not set")
                    + f". Set {FOLLOWER_OF_ENV}={pinned} and {FOLLOWER_KEY_FILE_ENV} to a key "
                    f"{pinned} issued, then start it")
    if not journal.enabled():
        if role in (None, journal.ROLE_PRIMARY):
            return None
        if role == journal.ROLE_FENCED:
            return (f"replication is off ({journal.ENABLE_ENV}), but " + _fenced_hint(base_dir, state)
                    + f"; turn replication back on ({journal.ENABLE_ENV}=true) first")
        return (f"{_state_file(base_dir)} says this box is {role}, but replication is off "
                f"({journal.ENABLE_ENV}): as a primary it would write its followed collections "
                "unjournalled and rerun every reaction. Turn replication back on with the "
                f"follower settings, or {LEAVE_HINT}")
    settings = follower_settings()
    if settings is not None:
        # A primary that has written nothing may become a follower (the
        # first pull adopts it); one that has, or any other role, may not.
        if role == journal.ROLE_PRIMARY and state.get("epoch_reason") == journal.PROMOTE_REASON:
            return _promoted_with_follower_env_hint(state)
        if role == journal.ROLE_FENCED:
            return _fenced_hint(base_dir, state)
        if role not in (None, journal.ROLE_FOLLOWER) and (
                role != journal.ROLE_PRIMARY or journal.bounds(base_dir)["head_seq"] > 0):
            return (f"{FOLLOWER_OF_ENV} is set, but replication/state.json says this box is "
                    f"{role}" + (" and has written entries of its own"
                                 if role == journal.ROLE_PRIMARY else "")
                    + f"; it does not follow again. Unset {FOLLOWER_OF_ENV} (a promoted box), "
                    "or move this box's data away to make it a new follower")
        adopt_role(base_dir, settings)
        return None
    if role == journal.ROLE_FENCED:
        # A fenced box starts, read-only: every write path refuses (append()
        # and the server's own checks) with a 409 naming the new primary, and
        # its daemon holds. Refusing the start instead would race the box's
        # own workers: the first to probe fences, the next one would then die.
        return None
    if role not in (None, journal.ROLE_PRIMARY):
        named = state.get("primary") if isinstance(state.get("primary"), str) else None
        return (f"replication/state.json says this box is {role}"
                + (f" of {named}" if named else "")
                + f", but {FOLLOWER_OF_ENV} is not set: as a primary it would take writes and run "
                f"every reaction its primary already ran. Set {FOLLOWER_OF_ENV} and "
                f"{FOLLOWER_KEY_FILE_ENV} to the primary it follows")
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
    if before == journal.ROLE_FENCED:
        # Leaving would make it a primary again in an epoch of its own,
        # beside the box that replaced it: two primaries.
        state = _state_or_empty(base_dir)
        raise LeaveRefused("this box is fenced: another box is the primary now. It does not "
                           "leave replication; " + _fenced_hint(base_dir, state))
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


# --- promotion, fencing, rejoining (replication plan, phase 6) ----------------------------
#
# Promotion is a person's act, never automatic: nothing here promotes a box
# because its primary went quiet. The order of every step is chosen so a
# crash part way leaves a state the same command finishes when run again,
# or one that refuses writes and reactions until it is; nothing is ever
# half applied, and no entry is deleted.
#
# What the operator changes, in order (the refusals below say the same):
#
#   promote   the follower: ``python -m object_replication promote`` (or POST
#             /admin/replication/promote) with the old primary stopped or cut
#             off; then unset DBBASIC_FOLLOWER_OF (and the follower key
#             settings) and restart its server and daemon. Until that restart
#             the box still refuses writes (the environment says follower) and
#             its daemon is held (state.json says primary).
#   fence     the old primary, if it comes back: its peer probe does it, or
#             ``fence`` by hand. From then on it takes no write to a
#             replicated collection and runs no reaction; its unreplicated
#             tail is copied to replication/set-aside/.
#   rejoin    the old primary (or a third follower still on it): ``rejoin
#             --primary <new>``, then set DBBASIC_FOLLOWER_OF to the new
#             primary with a key the new primary issued, and restart. Its first
#             pull reseeds.

STATE_PROMOTED = "promoted"
# A follower is promoted from these states without ``force``: its position
# is a complete copy of the primary's history up to that point.
# not_primary is not here: the box this follower followed says it is no
# longer the primary, which means another box was promoted already. A second
# promotion would make two primaries of one epoch, which nothing fences.
PROMOTABLE_STATES = frozenset({STATE_OK, STATE_UNREACHABLE, STATE_UNAUTHORIZED})
PROMOTE_WAIT_SECONDS = 30.0
PEERS_ENV = "DBBASIC_REPLICATION_PEERS"
PEER_KEY_FILE_ENV = "DBBASIC_REPLICATION_PEER_KEY_FILE"
PROBE_INTERVAL_ENV = "DBBASIC_REPLICATION_PROBE_SECONDS"
PROBE_INTERVAL_DEFAULT = 15
PROBE_TIMEOUT_SECONDS = 5.0
PROBE_MAX_BYTES = 64 * 1024
SET_ASIDE_DIR = "set-aside"
FENCED_ATTENTION_ID = "replication_fenced"


class PromotionRefused(Exception):
    """promote, fence or rejoin would not run; ``code`` names why (the
    admin routes answer 409 with it) and the text says what to do."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _data_hint(base_dir: Path | str) -> str:
    return str(Path(base_dir))


def promote_next_steps(base_dir: Path | str) -> list[str]:
    return [f"unset {FOLLOWER_OF_ENV} (and {FOLLOWER_KEY_FILE_ENV}) for this box's server "
            "and daemon",
            "restart its server and daemon: they take writes and run reactions from then on",
            "point the public name at this box",
            "mail, connectors and timed transitions stay held: they act on a row's state, and a "
            "'sent' mark the old primary wrote may not have arrived. Compare the queued mail "
            "with the old primary's set-aside (or its mail log) when you can, mark what was "
            "already sent, then run `python -m object_replication release-reactions "
            "--base-dir <data dir> --set-aside-checked`",
            "if the old primary comes back, it is fenced by its peer probe (or run `python -m "
            "object_replication fence` there); then rejoin it as a follower of this box"]


def rejoin_next_steps(base_dir: Path | str, primary: str) -> list[str]:
    return [f"set {FOLLOWER_OF_ENV}={primary} and {FOLLOWER_KEY_FILE_ENV} (a key that "
            f"{primary} issued) for this box's server and daemon",
            "restart its server and daemon: the first pull reseeds every followed collection",
            "the set-aside file under replication/set-aside/ stays: re-submit what it holds "
            "through the new primary's write API, by hand, if it is still wanted"]


def _pull_lock_wait(base_dir: Path | str, seconds: float) -> contextlib.AbstractContextManager[bool]:
    """The pull lock, waiting up to ``seconds`` for a pull to finish."""

    @contextlib.contextmanager
    def held() -> Iterator[bool]:
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            with _pull_lock(base_dir) as mine:
                if mine:
                    yield True
                    return
            if time.monotonic() >= deadline:
                yield False
                return
            time.sleep(0.05)

    return held()


def _check_url(value: Any, what: str) -> str:
    """A primary's (or peer's) base URL: https, or http with
    DBBASIC_REPLICATION_ALLOW_HTTP; a host, nothing else."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{what} must be a base URL")
    raw = value.strip()
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise ValueError(f"{what} is not a URL") from exc
    allow_http = os.environ.get(ALLOW_HTTP_ENV, "").strip().lower() in {"1", "true", "yes", "on"}
    if parts.scheme not in ({"https", "http"} if allow_http else {"https"}):
        raise ValueError(f"{what} must be an https:// URL (http:// only with {ALLOW_HTTP_ENV}=true)")
    if (not parts.hostname or parts.username or parts.password or parts.query
            or parts.fragment or _CONTROL_RE.search(raw)):
        raise ValueError(f"{what} must be a base URL: a host, no user, query or fragment")
    return raw.rstrip("/")


def _pending_stored(base_dir: Path | str, fstate: Mapping[str, Any],
                    streams: frozenset[str]) -> tuple[int, str, str | None]:
    """Where a promoted journal starts: (seq, chain, problem).

    follower.json names the entry it was storing (``pending``). If the
    follower stopped after storing it and before writing its position, the
    rows hold one entry more than the position says; the old primary's
    set-aside would then name a write this box already holds. So that entry
    is checked against the rows (writing nothing): stored, the position
    moves past it; not stored, it stays; anything else is a problem the
    person must look at (``force``)."""
    import object_device_tokens
    import object_records

    seq, chain = int(fstate["seq"]), str(fstate.get("chain") or "")
    pending = fstate.get("pending")
    if not isinstance(pending, dict) or pending.get("seq") != seq + 1:
        return seq, chain, None
    if pending.get("oversize"):
        return seq, chain, (f"entry {seq + 1} was being stored when the pull stopped and is too "
                            "large to have been kept for this check")
    try:
        entry = validate_entry(pending, seq=seq, chain=chain, epoch=int(fstate["epoch"]),
                               streams=streams)
    except (_Rejected, _ChainBroken) as exc:
        return seq, chain, f"entry {seq + 1}, being stored when the pull stopped, is unusable: {exc}"
    kind, stream, body = entry["kind"], entry["stream"], entry["body"]
    floors = fstate.get("floors") if isinstance(fstate.get("floors"), dict) else {}
    if (kind in (journal.KIND_EPOCH, journal.KIND_SETTLED) or stream not in streams
            or entry["seq"] <= int(floors.get(stream, 0))):
        outcome = "present"  # nothing of it is stored here, by design
    elif kind == journal.KIND_RECORD:
        outcome, _rev = object_records.apply_replicated_record(
            stream, body["id"], after=body["after"], fields=body["fields"],
            before_rev=body["before_rev"], after_rev=body["after_rev"], base_dir=base_dir,
            check_only=True)
    elif kind == journal.KIND_PRUNE:
        outcome, _problem = object_records.apply_replicated_prune(
            stream, [(pair[0], pair[1]) for pair in body["removed"]], base_dir=base_dir,
            check_only=True)
    else:
        outcome, _rev = object_device_tokens.apply_replicated_token(
            body["token_hash"], body["row"], before_rev=body["before_rev"],
            after_rev=body["after_rev"], compensation="compensates" in body,
            base_dir=base_dir, check_only=True)
    if outcome == "present":
        return entry["seq"], journal.line_hash(journal.encode_entry(entry)), None
    if outcome == "absent":
        return seq, chain, None
    return seq, chain, (f"entry {seq + 1} ({stream}) was being stored when the pull stopped, "
                        "and the row holds neither its old nor its new version")


def _followed_streams(fstate: Mapping[str, Any]) -> frozenset[str]:
    floors = fstate.get("floors") if isinstance(fstate.get("floors"), dict) else {}
    try:
        configured_streams = journal.settings().collections
    except journal.ReplicationConfigError:
        configured_streams = frozenset()
    return frozenset(floors) | frozenset(configured_streams)


def promote(base_dir: Path | str, *, expected_epoch: Any, primary_is_stopped: Any,
            force: bool = False, wait_seconds: float = PROMOTE_WAIT_SECONDS,
            now: float | None = None) -> dict[str, Any]:
    """Make this follower the primary of the next epoch (a person's act).

    1. ``primary_is_stopped`` must be True: the person says the old primary
       is stopped or cut off. Nothing here can know it.
    2. The pull is stopped: the pull lock is taken (waiting up to
       ``wait_seconds`` for a pull that is running to finish), so no entry
       is stored after the position is read.
    3. follower.json must hold a complete position at ``expected_epoch``, in
       a state that keeps it whole (ok, unreachable, unauthorized);
       not_primary (another box was promoted), diverged or anything else
       needs ``force``; a reseed under way is refused even with it (the
       rows are half replaced).
    4. state.json becomes the primary of epoch+1 and the journal's first
       entry, the epoch marker, continues the old primary's numbering after
       the position (journal.start_promoted_epoch).
    5. The reaction cursors are set so nothing before the promotion is
       dispatched, notified or scheduled again (set_reaction_cursors); only
       then does state.json say the promotion is done, and only then do the
       daemon's passes run (after the restart without DBBASIC_FOLLOWER_OF).

    Run again after a crash at any step, it finishes. Raises
    PromotionRefused (nothing changed) or ValueError for bad arguments."""
    moment = time.time() if now is None else now
    if primary_is_stopped is not True:
        raise PromotionRefused(
            "confirmation_required",
            "say primary_is_stopped: the old primary must be stopped or cut off from every "
            "client first (a promotion never happens by itself, and two primaries taking "
            "writes is exactly what it must not cause)")
    if isinstance(expected_epoch, bool) or not isinstance(expected_epoch, int) or expected_epoch < 1:
        raise ValueError("expected_epoch must be the follower's epoch (a whole number, 1 or more)")
    current = journal.read_state(base_dir)
    role = (current or {}).get("role")
    if role == journal.ROLE_PRIMARY and journal.promotion_incomplete(current):
        return _complete_promotion(base_dir, current or {}, moment, resumed=True)
    if role == journal.ROLE_PRIMARY and (current or {}).get("epoch_reason") == journal.PROMOTE_REASON \
            and int((current or {}).get("epoch") or 0) == expected_epoch + 1:
        return {**_promotion_answer(base_dir, current or {}), "already": True}
    if role != journal.ROLE_FOLLOWER:
        raise PromotionRefused("not_follower", f"this box is {role or 'not replicating'}; only a "
                               "follower is promoted")
    with _pull_lock_wait(base_dir, wait_seconds) as mine:
        if not mine:
            raise PromotionRefused(
                "busy", f"a pull is running on this box and did not finish within "
                f"{wait_seconds:g}s; stop the daemon or try again")
        fstate = read_follower_state(base_dir)
        if (fstate is None or not _is_int(fstate.get("seq")) or fstate.get("reseed_started")
                or fstate.get("state") == STATE_RESEEDING or not _is_int(fstate.get("epoch"))
                or fstate["epoch"] < 1):
            raise PromotionRefused(
                "no_position", "this follower does not hold a complete copy (no position, or a "
                "reseed is under way): it cannot be promoted")
        if fstate["epoch"] != expected_epoch:
            raise PromotionRefused(
                "epoch_differs", f"this follower is at epoch {fstate['epoch']}, not "
                f"{expected_epoch}: look at GET /admin/replication before promoting")
        name = fstate.get("state")
        if name == STATE_NOT_PRIMARY and not force:
            raise PromotionRefused(
                "primary_elsewhere", f"this follower's primary says it is not the primary any "
                f"more ({fstate.get('last_error')}): another box was most likely promoted "
                "already. Promoting this one too would make two primaries of the same epoch. "
                "Rejoin it to the new primary instead; promote with force only if you know no "
                "other box was promoted")
        if name not in PROMOTABLE_STATES and not force:
            raise PromotionRefused(
                "not_promotable", f"this follower is {name} ({fstate.get('last_error')}); its "
                "copy may not be the primary's. Look first; promote with force to do it anyway")
        streams = _followed_streams(fstate)
        seq, chain, problem = _pending_stored(base_dir, fstate, streams)
        if problem is not None and not force:
            raise PromotionRefused("pending_entry", problem + "; look first, then promote with "
                                   "force")
        seq, chain, undone = _undo_open_batch(base_dir, fstate, seq, chain, streams, force=force)
        # After a reseed a collection's snapshot may hold entries past the
        # position: the new epoch says so (epoch_floors), and the old
        # primary leaves them out of its set-aside.
        held = fstate.get("floors") if isinstance(fstate.get("floors"), dict) else {}
        floors = {str(name): int(value) for name, value in held.items()
                  if _is_int(value) and int(value) > seq and name in streams}
        epoch = max(int(fstate["epoch"]), int((current or {}).get("epoch") or 1)) + 1
        state = journal.start_promoted_epoch(base_dir, epoch=epoch, after_seq=seq, chain=chain,
                                             old_primary=fstate.get("primary"), at=_utc(moment),
                                             floors=floors)
        fstate.update(state=STATE_PROMOTED, pending=None, last_error=None,
                      next_attempt_at=None, promoted_at=_utc(moment))
        _save(base_dir, fstate)
    _ROLE_CACHE.clear()
    _ops_event(base_dir, {"event": "promoted", "epoch": epoch, "started_after_seq": seq,
                          "old_primary": fstate.get("primary"), "forced": bool(force),
                          "follower_state": name, "problem": problem,
                          "undone_entries": undone})
    return {**_complete_promotion(base_dir, state, moment, resumed=False),
            "undone_entries": undone}


def _complete_promotion(base_dir: Path | str, state: Mapping[str, Any], moment: float, *,
                        resumed: bool) -> dict[str, Any]:
    cursors = set_reaction_cursors(base_dir, now=moment)
    final = journal.finish_promotion(base_dir)
    _ROLE_CACHE.clear()
    _ops_event(base_dir, {"event": "promotion_complete", "epoch": final.get("epoch"),
                          "resumed": resumed, "reaction_cursors": cursors})
    sync_held_attention(base_dir)
    answer = {**_promotion_answer(base_dir, final), "reaction_cursors": cursors,
              "resumed": resumed,
              "reaction_cursor_ahead_seconds": cursors.get("cursor_ahead_seconds", 0)}
    if answer["reaction_cursor_ahead_seconds"] > 1:
        answer["next_steps"] = [
            f"the old primary's clock was {answer['reaction_cursor_ahead_seconds']}s ahead of "
            "this box's: handlers and notifications for changes made here in that time will "
            "not run. Correct the clocks; re-run what matters by hand", *answer["next_steps"]]
    return answer


def _promotion_answer(base_dir: Path | str, state: Mapping[str, Any]) -> dict[str, Any]:
    promoted = state.get("promotion") if isinstance(state.get("promotion"), dict) else {}
    return {"role": state.get("role"), "epoch": state.get("epoch"),
            "started_after_seq": state.get("epoch_started_after_seq"),
            "chain": state.get("epoch_chain"), "old_primary": promoted.get("old_primary"),
            "floors": dict(state.get("epoch_floors") or {}),
            "row_reactions": promoted.get("row_reactions") or journal.ROW_REACTIONS_RUNNING,
            "next_steps": promote_next_steps(base_dir)}


def set_reaction_cursors(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any]:
    """Step 5 of a promotion: nothing that happened before it reacts here.

    Every stored change line came from the old primary, which already
    dispatched its handlers, notified, mailed and ran its schedules. The
    change-dispatch and notify cursors (change-log timestamps) are set to
    the later of now and the newest change line any collection holds (the
    old primary's clock may be ahead of this one), the dispatch marker is
    cleared, and the scheduler's tasks are given a next run counted from now
    (object_schedule.restart_after_promotion). Idempotent: the box takes no
    write until the promotion is done, so a cursor set again later skips
    nothing of its own."""
    import object_change_dispatch
    import object_schedule

    moment = time.time() if now is None else now
    cursor = object_change_dispatch.promotion_cursor(base_dir, now=moment)
    object_change_dispatch.set_cursors_after_promotion(base_dir, cursor)
    scheduled = object_schedule.restart_after_promotion(base_dir, now=int(moment))
    # The cursors are timestamps. If the old primary's clock ran ahead of
    # this box's, this box's own changes stamped before the cursor are never
    # dispatched or notified: said loudly, never silently.
    stamp = object_change_dispatch._parse_stamp(cursor)
    ahead = max(0, int(stamp.timestamp() - moment)) if stamp is not None else 0
    if ahead > 1:
        _ops_event(base_dir, {"event": "reaction_cursor_ahead", "seconds": ahead,
                              "cursor": cursor})
    return {"change_cursor": cursor, "scheduled_tasks": scheduled,
            "cursor_ahead_seconds": ahead}


# --- fencing and the set-aside ---------------------------------------------------------------


def fence(base_dir: Path | str, *, epoch: Any, primary: Any, started_after_seq: Any,
          chain: Any = None, floors: Any = None, how: str = "operator",
          now: float | None = None) -> dict[str, Any]:
    """Fence this (old) primary: ``primary`` holds ``epoch`` and started it
    after entry ``started_after_seq`` (whose hash is ``chain``, when given).

    In order: state.json says fenced (from that moment every journalled
    write is refused, 409 naming the new primary; the daemon is held and
    runs no reaction), then the entries after ``started_after_seq`` are
    copied byte for byte to replication/set-aside/ (complete_set_aside),
    then one ops event and one attention item say how many. Nothing is
    applied, merged or deleted. Run again, it finishes what a crash left.
    PromotionRefused when ``epoch`` is not above this box's, or it is a
    follower.

    ``floors`` is the new primary's ``epoch_floors`` ({} when it has none):
    entries it already holds by a snapshot are kept apart from the set-aside
    (complete_set_aside). Not given (None), the set-aside cannot be shown
    exact. Given by an operator while ``primary`` is a configured peer that
    answers, they must be the floors its status shows: PromotionRefused
    (``floors_differ``) before anything changes."""
    moment = time.time() if now is None else now
    if floors is not None and not valid_floors(floors):
        raise ValueError("floors must be the new primary's epoch_floors: {collection: seq}")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 2:
        raise ValueError("epoch must be the new primary's epoch (2 or more)")
    if (isinstance(started_after_seq, bool) or not isinstance(started_after_seq, int)
            or started_after_seq < 0):
        raise ValueError("started_after_seq must be the seq the new primary started after")
    if chain is not None and (not isinstance(chain, str) or not (
            _HASH_RE.fullmatch(chain) or (chain == "" and started_after_seq == 0))):
        raise ValueError("chain must be the hash of entry started_after_seq")
    url = _check_url(primary, "primary")
    # Floors only show a set-aside exact when they are the new primary's
    # own: read from its status by the probe, or typed by hand and the same
    # as its status shows now.
    confirmed = floors is not None and how == "peer_probe"
    if floors is not None and how == "operator":
        theirs = _peer_floors(url, epoch)
        if theirs is not None and theirs != {k: int(v) for k, v in floors.items()}:
            raise PromotionRefused("floors_differ", (
                f"the floors given ({json.dumps(floors, sort_keys=True)}) are not the ones "
                f"{url} shows in its status ({json.dumps(theirs, sort_keys=True)}): copy them "
                "from there"))
        confirmed = theirs is not None
    fenced_by = {"epoch": epoch, "primary": url, "started_after_seq": started_after_seq,
                 "chain": chain, "floors": floors, "floors_confirmed": confirmed,
                 "at": _utc(moment), "how": how}
    try:
        state, changed = journal.fence_state(base_dir, fenced_by)
    except journal.NotPrimaryError as exc:  # pragma: no cover - fence_state raises ReplicationError
        raise PromotionRefused("not_primary", str(exc)) from exc
    except journal.JournalCorruptError:
        raise
    except journal.ReplicationError as exc:
        raise PromotionRefused("not_fenced", str(exc)) from exc
    _ROLE_CACHE.clear()
    if changed:
        _ops_event(base_dir, {"event": "fenced", "epoch": state.get("epoch"),
                              "fenced_by": fenced_by})
    summary = complete_set_aside(base_dir, now=moment)
    sync_fenced_attention(base_dir)
    sync_held_attention(base_dir)  # a fence ends a promotion's hold
    return {"role": journal.ROLE_FENCED, "fenced_by": state.get("fenced_by"),
            "set_aside": summary, "changed": changed}


def valid_floors(value: Any) -> bool:
    """``epoch_floors`` as a status shows them: {collection: seq >= 0}."""
    return isinstance(value, dict) and all(
        isinstance(k, str) and _is_int(v) and v >= 0 for k, v in value.items())


def _peer_floors(url: str, epoch: int) -> dict[str, int] | None:
    """The epoch_floors that ``url``'s status shows when it is a configured
    peer that answers as primary of ``epoch``; None when that cannot be
    asked (not a peer, no key, unreachable, another answer)."""
    try:
        settings = peer_settings()
        if settings is None or url not in settings.peers:
            return None
        answer = _peer_transport(url, read_key(settings.key_file))()
        if answer.status != 200:
            return None
        payload = _json_answer(answer, PROBE_MAX_BYTES, 10_000)
    except Exception:  # noqa: BLE001 - nothing to compare with
        return None
    if (not isinstance(payload, dict) or payload.get("role") != journal.ROLE_PRIMARY
            or payload.get("epoch") != epoch or not valid_floors(payload.get("epoch_floors"))):
        return None
    return {k: int(v) for k, v in payload["epoch_floors"].items()}


def _write_aside_file(directory: Path, name: str, lines: list[bytes]) -> None:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / name
    temp = directory / f".{name}.{os.getpid()}.tmp"
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        payload = b"".join(line + b"\n" for line in lines)
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temp, target)
    _fsync_directory(directory)


def set_aside_dir(base_dir: Path | str) -> Path:
    return journal.replication_dir(base_dir) / SET_ASIDE_DIR


def complete_set_aside(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any] | None:
    """Copy a fenced box's unreplicated tail aside, once: exactly the
    entries with seq above the one the new primary started after, byte for
    byte, to ``set-aside/epoch-<old epoch>-<first>-<last>.jsonl`` (temp file,
    fsync, rename), and record what was copied in state.json. None when the
    box is not fenced; the stored summary when it was done before.

    ``exact`` is False (with ``problems``) when the copy cannot be shown to
    be exactly that tail: the new primary's starting entry is not in this
    journal (pruned, or this journal ends before it), or its hash is not
    the one the new primary continued from (the histories forked earlier),
    or no hash was given to check. The copy is still made of everything
    after that seq; rejoin then refuses without ``force``.

    The entries the new primary's floors say it holds by a snapshot are
    copied to a file of their own beside it (``held_file``), never dropped.
    A floor is used only when it fits this history: one above this box's
    head is not used and makes the set-aside not exact; one for a collection
    with no entry in the tail leaves nothing out. Entries kept apart count
    toward exact only when the floors were confirmed by the new primary's
    status (``fenced_by.floors_confirmed``)."""
    moment = time.time() if now is None else now
    state = journal.read_state(base_dir)
    if not state or state.get("role") != journal.ROLE_FENCED:
        return None
    current = state.get("set_aside") if isinstance(state.get("set_aside"), dict) else {}
    if current and not current.get("pending"):
        return current
    fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
    after = int(fenced_by.get("started_after_seq") or 0)
    tail = journal.fenced_tail(base_dir, after)
    lines: list[bytes] = tail["lines"]
    problems: list[str] = []
    head, oldest = tail["head_seq"], tail["oldest_seq"]
    chain = fenced_by.get("chain")
    if head < after:
        problems.append(f"the new primary started after entry {after}, but this box's journal "
                        f"ends at {head}: their histories differ")
    elif tail["fork_hash"] is None:
        problems.append(f"entry {after} is no longer in this box's journal, so the point the new "
                        "primary continued from could not be checked")
    elif chain is None:
        problems.append("no chain was given, so the point the new primary continued from was "
                        "not checked")
    elif tail["fork_hash"] != chain:
        problems.append(f"entry {after} here is not the entry the new primary continued from: "
                        "the two histories differ before it")
    floors = fenced_by.get("floors")
    if not valid_floors(floors):
        problems.append("the new primary's epoch_floors were not given, so entries it may "
                        "already hold from a snapshot could not be left out")
        floors = {}
    if head > after and oldest > after + 1:
        problems.append(f"entries {after + 1}..{oldest - 1} were pruned before the fence and "
                        "are not in the set-aside")
    entries = [json.loads(line) for line in lines]
    if entries and entries[0]["seq"] == after + 1:
        first_of_batch, last_of_batch = journal.batch_span(entries[0])
        if first_of_batch <= after:
            problems.append(f"the new primary started inside batch {first_of_batch}.."
                            f"{last_of_batch} (one write): entries {first_of_batch}..{after} of "
                            "it are there, the rest are set aside here")
    # What the new primary holds by a snapshot taken past its start is not
    # unreplicated: kept apart (and counted). Only floors that fit this
    # history are used.
    in_tail = {entry["stream"] for entry in entries}
    usable: dict[str, int] = {}
    for stream, floor in sorted(floors.items()):
        floor = int(floor)
        if floor <= after:
            continue  # leaves out nothing
        if floor > head:
            problems.append(f"the floor given for {stream} ({floor}) is above this box's head "
                            f"({head}): it does not come from this history, so it was not used")
        elif stream not in in_tail:
            continue  # leaves out nothing
        else:
            usable[stream] = floor
    kept, apart = [], []
    for line, entry in zip(lines, entries):
        (apart if entry["seq"] <= usable.get(entry["stream"], 0) else kept).append((line, entry))
    held = len(apart)
    if held and not fenced_by.get("floors_confirmed"):
        problems.append(f"{held} entries were kept apart (held_file) by floors not confirmed "
                        "by the new primary's status (typed by hand, and it could not be "
                        "asked): compare them with its status before rejoining")
    lines = [line for line, _entry in kept]
    entries = [entry for _line, entry in kept]
    streams: dict[str, int] = {}
    revoked: list[str] = []
    for entry in entries:
        streams[entry["stream"]] = streams.get(entry["stream"], 0) + 1
        body = entry.get("body") or {}
        if entry.get("kind") == journal.KIND_DEVICE_TOKEN and isinstance(body.get("row"), dict) \
                and body["row"].get("revoked_at") and not (body.get("before") or {}).get("revoked_at"):
            revoked.append(str(body["row"].get("name") or ""))
    epoch = int(state.get("epoch") or 0)
    name = held_name = None
    if apart:
        held_name = f"epoch-{epoch}-{apart[0][1]['seq']}-{apart[-1][1]['seq']}.held.jsonl"
        _write_aside_file(set_aside_dir(base_dir), held_name, [line for line, _e in apart])
    if entries:
        first, last = entries[0]["seq"], entries[-1]["seq"]
        name = f"epoch-{epoch}-{first}-{last}.jsonl"
        _write_aside_file(set_aside_dir(base_dir), name, lines)
    summary = {"pending": False, "count": len(entries),
               "first_seq": entries[0]["seq"] if entries else None,
               "last_seq": entries[-1]["seq"] if entries else None,
               "seqs": [entry["seq"] for entry in entries][:10000],
               "file": f"{SET_ASIDE_DIR}/{name}" if name else None, "epoch": epoch,
               "after_seq": after, "streams": streams, "device_token_revocations": revoked,
               "held_by_new_primary": held,
               "held_file": f"{SET_ASIDE_DIR}/{held_name}" if held_name else None,
               "exact": not problems, "problems": problems, "at": _utc(moment)}
    journal.record_set_aside(base_dir, summary)
    _ops_event(base_dir, {"event": "set_aside", **{key: summary[key] for key in (
        "count", "first_seq", "last_seq", "file", "exact", "problems",
        "device_token_revocations")}})
    return summary


SPLIT_FILE = "split-primary.json"
SPLIT_ATTENTION_ID = "replication_split_primary"


def read_split(base_dir: Path | str) -> dict[str, Any] | None:
    try:
        value = json.loads((journal.replication_dir(base_dir) / SPLIT_FILE).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _split_attention_item(split: Mapping[str, Any] | None) -> dict[str, str] | None:
    if not split:
        return None
    return {"label": "Replication: two primaries", "path": "/admin/replication",
            "detail": (f"two primaries of epoch {split.get('epoch')}: this box and "
                       f"{split.get('peer')} both take writes. Stop one, then fence it by hand "
                       "and rejoin it")[:200]}


def _record_split(base_dir: Path | str, split: Mapping[str, Any] | None, *,
                  all_answered: bool) -> None:
    path = journal.replication_dir(base_dir) / SPLIT_FILE
    try:
        import object_attention

        if split:
            if read_split(base_dir) is None:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
                temp.write_text(json.dumps(dict(split), sort_keys=True))
                os.replace(temp, path)
            object_attention.put_system_item(SPLIT_ATTENTION_ID, base_dir=base_dir,
                                             **_split_attention_item(split))
        elif all_answered and path.exists():
            path.unlink(missing_ok=True)
            object_attention.remove_system_item(SPLIT_ATTENTION_ID, base_dir=base_dir)
    except Exception:  # noqa: BLE001 - the ops event already says it
        pass


def _fenced_attention_item(state: Mapping[str, Any] | None) -> dict[str, str] | None:
    if not state or state.get("role") != journal.ROLE_FENCED:
        return None
    fenced_by = state.get("fenced_by") if isinstance(state.get("fenced_by"), dict) else {}
    aside = state.get("set_aside") if isinstance(state.get("set_aside"), dict) else {}
    detail = (f"{fenced_by.get('primary')} is the primary since epoch {fenced_by.get('epoch')}; "
              f"{aside.get('count', '?')} unreplicated write(s) set aside")
    if aside.get("device_token_revocations"):
        detail += (f", {len(aside['device_token_revocations'])} of them device-token revocations "
                   "to repeat on the new primary")
    if aside.get("problems"):
        detail += "; NOT EXACT: " + "; ".join(aside["problems"])
    return {"label": "Replication: this box is fenced", "detail": detail[:200],
            "path": "/admin/replication"}


def sync_fenced_attention(base_dir: Path | str) -> str | None:
    """One attention item while this box is fenced, none otherwise. Never
    raises (state.json and the ops log already say it)."""
    try:
        import object_attention

        item = _fenced_attention_item(journal.read_state(base_dir))
        if item is None:
            changed = object_attention.remove_system_item(FENCED_ATTENTION_ID, base_dir=base_dir)
            return "cleared" if changed else None
        written = object_attention.put_system_item(FENCED_ATTENTION_ID, base_dir=base_dir, **item)
        return "raised" if written == object_attention.SYSTEM_ITEM_WRITTEN else None
    except Exception:  # noqa: BLE001
        return None


# --- rejoin --------------------------------------------------------------------------------


def _keep_replicated_files(base_dir: Path | str, epoch: int, moment: float) -> str:
    """Copy every replicated collection's files (and the device-token store)
    to replication/retired/data-epoch-<e>-<time>/data/..., fsynced. Returns
    the path under replication/. Done before a forced rejoin's reseed."""
    import shutil

    import object_device_tokens
    import object_records

    data = Path(base_dir)
    name = f"data-epoch-{epoch}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(moment))}"
    target = journal.replication_dir(base_dir) / journal.RETIRED_DIR / name / "data"
    sources = []
    for stream in sorted(journal.replicated_streams()):
        if stream == object_device_tokens.STREAM:
            sources.append(object_device_tokens.device_tokens_path(base_dir))
        else:
            sources.append(object_records.collection_records_file(stream, base_dir=base_dir).parent)
    for source in sources:
        if not source.exists():
            continue
        destination = target / source.relative_to(data)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, destination, dirs_exist_ok=True)
        else:
            shutil.copy2(source, destination)
    for path in sorted(target.rglob("*")):
        if path.is_file():
            fd = os.open(path, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    return f"{journal.RETIRED_DIR}/{name}"


def rejoin(base_dir: Path | str, primary: Any, *, force: bool = False,
           now: float | None = None) -> dict[str, Any]:
    """Make this box a follower of ``primary`` (the new primary).

    A fenced box: its set-aside is finished first (and must be exact, or
    ``force``); state.json says follower of ``primary`` and the old journal
    is moved to replication/retired/ (journal.retire_to_follower); a fresh
    follower.json makes the first pull reseed every followed collection.

    A follower still pointed at the old primary: only the URL changes; its
    position (old epoch) is kept, so its first pull from the new primary is
    answered 410 and it reseeds, applying nothing of the old epoch.

    The environment must then follow (DBBASIC_FOLLOWER_OF=primary, a key
    from it) and the box be restarted; the answer's next_steps say so."""
    moment = time.time() if now is None else now
    url = _check_url(primary, "primary")
    state = journal.read_state(base_dir)
    role = (state or {}).get("role")
    if role == journal.ROLE_FENCED or (role == journal.ROLE_FOLLOWER
                                       and (state or {}).get("retire_journal")):
        kept_copy = None
        if role == journal.ROLE_FENCED:
            summary = complete_set_aside(base_dir, now=moment) or {}
            if not summary.get("exact") and not force:
                raise PromotionRefused(
                    "set_aside_not_exact", "the set-aside could not be shown to be exactly the "
                    "unreplicated tail (" + "; ".join(summary.get("problems") or ["unknown"])
                    + "). Look at it first. Rejoin with force to go on: the old journal and a "
                    "copy of every replicated collection's files are then kept under "
                    "replication/retired/, because the reseed replaces the rows and some of "
                    "this box's writes may be nowhere else")
            if not summary.get("exact"):
                # Some of this box's writes may be in no set-aside (pruned
                # entries, a fork before the start): their only copy is the
                # rows the reseed is about to replace.
                kept_copy = _keep_replicated_files(base_dir, int((state or {}).get("epoch") or 0),
                                                   moment)
        with _pull_lock(base_dir) as mine:
            if not mine:
                raise PromotionRefused("busy", "a pull runs on this box; stop the daemon first")
            import secrets

            journal.retire_to_follower(base_dir, url, secrets.token_hex(16), _utc(moment))
            _save(base_dir, _fresh_state(url))
        how = "fenced"
        if kept_copy is not None:
            _ops_event(base_dir, {"event": "rejoin_kept_files", "path": kept_copy})
    elif role == journal.ROLE_FOLLOWER:
        with _pull_lock(base_dir) as mine:
            if not mine:
                raise PromotionRefused("busy", "a pull runs on this box; stop the daemon first")
            journal.repoint_follower(base_dir, url)
            fstate = read_follower_state(base_dir)
            if fstate is not None:
                fstate.update(primary=url, failures=0, next_attempt_at=None, last_error=None)
                _save(base_dir, fstate)
        how = "follower"
    else:
        raise PromotionRefused(
            "not_fenced", f"this box is {role or 'not replicating'}: a primary is fenced first "
            "(by the new primary's epoch), then rejoins")
    _ROLE_CACHE.clear()
    _ops_event(base_dir, {"event": "rejoined", "from_role": how, "primary": url})
    sync_fenced_attention(base_dir)
    sync_held_attention(base_dir)
    steps = rejoin_next_steps(base_dir, url)
    if how == "fenced" and kept_copy is not None:
        steps.append(f"the set-aside was not exact: a copy of this box's replicated collections "
                     f"as they were (data/collections/..., data/identity/...) is kept in "
                     f"replication/{kept_copy}; compare it with the new primary before "
                     "deleting it")
    return {"role": journal.ROLE_FOLLOWER, "primary": url, "from_role": how,
            "next_steps": steps}


# --- the peer probe ------------------------------------------------------------------------


@dataclass(frozen=True)
class PeerSettings:
    peers: tuple[str, ...]
    key_file: str
    interval: int


def peer_settings(env: Mapping[str, str] | None = None) -> PeerSettings | None:
    """DBBASIC_REPLICATION_PEERS (comma-separated base URLs) and the key
    file holding a replication key each peer accepts. None when unset or
    replication is off; ReplicationConfigError for a bad value."""
    source = os.environ if env is None else env
    raw = str(source.get(PEERS_ENV, "")).strip()
    if not raw or not journal.settings(source).enabled:
        return None
    peers = []
    for part in raw.split(","):
        if not part.strip():
            continue
        try:
            peers.append(_check_url(part, PEERS_ENV))
        except ValueError as exc:
            raise journal.ReplicationConfigError(str(exc)) from exc
    key_file = str(source.get(PEER_KEY_FILE_ENV, "")).strip()
    if not key_file or not os.path.isabs(key_file):
        raise journal.ReplicationConfigError(
            f"{PEERS_ENV} is set, so {PEER_KEY_FILE_ENV} must name the file (absolute, "
            "owner-only) holding a replication key the peers issued")
    try:
        interval = int(str(source.get(PROBE_INTERVAL_ENV, "")).strip() or PROBE_INTERVAL_DEFAULT)
    except ValueError:
        interval = PROBE_INTERVAL_DEFAULT
    return PeerSettings(tuple(dict.fromkeys(peers)), key_file, max(1, interval))


def _peer_transport(peer: str, key: str) -> Callable[[], Answer]:
    def call() -> Answer:
        req = urllib.request.Request(f"{peer}/replication/status", method="GET")
        req.add_unredirected_header("Authorization", f"Bearer {key}")
        req.add_unredirected_header("Accept", "application/json")
        connections = _Connections()
        timer = threading.Timer(PROBE_TIMEOUT_SECONDS * 2, connections.expire)
        timer.daemon = True
        timer.start()
        try:
            return _request(_opener(connections), req, PROBE_MAX_BYTES, connections,
                            timeout=PROBE_TIMEOUT_SECONDS)
        finally:
            timer.cancel()

    return call


_SPLIT_REPORTED: set[tuple[str, str, int]] = set()


def probe_peers(base_dir: Path | str, *, transport: Callable[[str], Answer] | None = None,
                now: float | None = None) -> dict[str, Any]:
    """_probe_peers, then what it could not do is kept for the warning (a
    probe that cannot ask a peer never fences; it is not silent either)."""
    result = _probe_peers(base_dir, transport=transport, now=now)
    if result.get("probed") or result.get("error"):
        _record_probe(base_dir, result, time.time() if now is None else now)
    return result


def _probe_peers(base_dir: Path | str, *, transport: Callable[[str], Answer] | None = None,
                 now: float | None = None) -> dict[str, Any]:
    """Ask each configured peer's GET /replication/status whether it is the
    primary of a higher epoch; if one is, fence this box (fence, how
    ``peer_probe``). Only on a primary. The trust is the TLS identity of a
    URL the operator configured, never anything a caller sent: a pull that
    arrives with a higher epoch only asks for a probe.

    A peer that cannot be reached changes nothing (the partition case: this
    box stays primary, which is why promotion is a person's act). A peer
    that is primary of the SAME epoch is a split no probe can decide: one
    ops event per pair, no fence. Returns {"probed","fenced","peers"}."""
    settings = peer_settings()
    result: dict[str, Any] = {"probed": 0, "fenced": False, "peers": {}}
    if settings is None:
        return result
    role = stored_role(base_dir)
    if role not in (None, journal.ROLE_PRIMARY):
        result["skipped"] = role
        return result
    state = journal.read_state(base_dir) or {}
    ours = int(state.get("epoch") or 1)
    try:
        key = read_key(settings.key_file)
    except KeyFileError as exc:
        result["error"] = str(exc)
        return result
    outcomes: dict[str, dict[str, Any]] = result.setdefault("outcomes", {})
    for peer in settings.peers:
        result["probed"] += 1
        try:
            answer = transport(peer) if transport is not None else _peer_transport(peer, key)()
        except Unreachable as exc:
            result["peers"][peer] = f"unreachable: {str(exc)[:200]}"
            outcomes[peer] = _outcome(PROBE_UNREACHABLE, detail=str(exc))
            continue
        if answer.status != 200:
            result["peers"][peer] = f"answered {answer.status}"
            outcomes[peer] = _outcome(PROBE_AUTH_REFUSED if answer.status in (401, 403)
                                      else PROBE_REFUSED, detail=f"answered {answer.status}")
            continue
        try:
            payload = _json_answer(answer, PROBE_MAX_BYTES, 10_000)
        except _Rejected:
            payload = None
        if not isinstance(payload, dict):
            result["peers"][peer] = "answer refused"
            outcomes[peer] = _outcome(PROBE_REFUSED, detail="not a status")
            continue
        # Only a known role and an int epoch in range go any further (to
        # probe.json, /admin/replication, a decision): it is the peer's text.
        their_role = payload.get("role") if payload.get("role") in _KNOWN_ROLES else None
        their_epoch = payload.get("epoch")
        if not _is_int(their_epoch) or not 0 <= their_epoch < 2 ** 53:
            their_epoch = None
        result["peers"][peer] = f"{their_role} at epoch {their_epoch}"
        outcomes[peer] = _outcome(PROBE_ANSWERED, role=their_role, epoch=their_epoch)
        if their_role != journal.ROLE_PRIMARY or their_epoch is None:
            continue
        if their_epoch > ours:
            started, chain = payload.get("epoch_started_after_seq"), payload.get("epoch_chain")
            if not _is_int(started) or started < 0:
                result["peers"][peer] += " (no starting seq: not fenced by it)"
                outcomes[peer] = _hold_newer(base_dir, peer, their_epoch,
                                             "it gave no starting seq", now)
                continue
            if not (isinstance(chain, str) and (_HASH_RE.fullmatch(chain) or chain == "")):
                chain = None
            floors = payload.get("epoch_floors")
            if floors is not None and not valid_floors(floors):
                # Fenced all the same (a higher epoch is the fact that
                # matters), without floors: the set-aside is then not exact.
                _ops_event(base_dir, {"event": "peer_floors_malformed", "peer": peer,
                                      "epoch": their_epoch})
                result["peers"][peer] += " (its epoch_floors are malformed: not used)"
                floors = None
            try:
                fenced = fence(base_dir, epoch=their_epoch, primary=peer, started_after_seq=started,
                               chain=chain if chain != "" or started == 0 else None,
                               floors=floors, how="peer_probe", now=now)
            except (PromotionRefused, ValueError) as exc:
                result["peers"][peer] += f" (fence refused: {str(exc)[:200]})"
                outcomes[peer] = _hold_newer(base_dir, peer, their_epoch,
                                             f"the fence was refused: {exc}", now)
                continue
            outcomes[peer] = _outcome(PROBE_FENCED, role=their_role, epoch=their_epoch)
            result.update(fenced=True, fenced_by=fenced["fenced_by"])
            return result
        if their_epoch == ours:
            outcomes[peer] = _outcome(PROBE_SPLIT, role=their_role, epoch=their_epoch)
            split = {"peer": peer, "epoch": ours, "at": _utc(time.time() if now is None
                                                               else now)}
            mark = (str(base_dir), peer, ours)
            if mark not in _SPLIT_REPORTED:
                _SPLIT_REPORTED.add(mark)
                _ops_event(base_dir, {"event": "split_primary", "peer": peer, "epoch": ours})
            result["split_primary"] = split
    # Kept on disk and as an attention item while it lasts (every process,
    # every restart), cleared by the first probe that no longer finds it.
    _record_split(base_dir, result.get("split_primary"),
                  all_answered=all(not str(text).startswith(("unreachable", "answered"))
                                   for text in result["peers"].values()))
    return result


# --- a primary nothing can fence ------------------------------------------------------------
#
# A primary learns it was replaced only by asking its peers. One with
# followers (active replication keys) and no DBBASIC_REPLICATION_PEERS asks
# nobody: brought back after a promotion with its old environment, it takes
# writes as a second primary of the old epoch. It cannot tell that case from
# a healthy restart (a follower that is down looks the same as one that was
# promoted), so writes are not refused: every restart of a healthy primary
# would be an outage. Instead it says so wherever an operator looks: the
# startup log, GET /admin/replication, an attention item and the ops log.

NO_PEERS_OK_ENV = "DBBASIC_REPLICATION_NO_PEERS_OK"
NO_PEERS_ATTENTION_ID = "replication_no_peers"
_NO_PEERS_REPORTED: set[str] = set()


# What the last probe found, kept on disk: the probe runs in the daemon, and
# the server (GET /admin/replication, the warning) is another process. A
# probe that cannot ask a peer never fences (the partition case), but the
# box must not stay silent about it.
PROBE_FILE = "probe.json"
PROBE_ANSWERED = "answered"
PROBE_FENCED = "fenced"
PROBE_NEWER_PRIMARY = "newer_primary"  # a higher epoch that could not fence: writes held
PROBE_UNREACHABLE = "unreachable"
PROBE_KEY_UNREADABLE = "key_unreadable"
PROBE_AUTH_REFUSED = "auth_refused"
PROBE_REFUSED = "refused"  # an answer that is not a usable status
PROBE_SPLIT = "split_primary"  # a primary of the same epoch
# Most telling first: the outcome of a probe is its peers' worst.
_PROBE_ORDER = (PROBE_FENCED, PROBE_NEWER_PRIMARY, PROBE_KEY_UNREADABLE, PROBE_AUTH_REFUSED,
                PROBE_UNREACHABLE, PROBE_REFUSED, PROBE_SPLIT, PROBE_ANSWERED)
_KNOWN_ROLES = (journal.ROLE_PRIMARY, journal.ROLE_FOLLOWER, journal.ROLE_FENCED)
# A record older than this many probe intervals (or none, once the process
# has run that long) means the probe is not running: the daemon may be down.
PROBE_STALE_INTERVALS = 3
_PROCESS_STARTED = time.time()


def _outcome(outcome: str, *, role: str | None = None, epoch: int | None = None,
             detail: str | None = None) -> dict[str, Any]:
    return {"outcome": outcome, "role": role, "epoch": epoch,
            "detail": None if detail is None else str(detail)[:200]}


def _hold_newer(base_dir: Path | str, peer: str, epoch: int, why: str,
                now: float | None) -> dict[str, Any]:
    """A configured peer, reached and answering as the primary of a higher
    epoch, that could not fence this box: certain evidence of another
    primary, so journalled writes are held (journal.hold_for_newer_primary)
    until a person fences this box or confirms it."""
    seen = {"peer": peer, "epoch": epoch, "why": why[:200],
            "at": _utc(time.time() if now is None else now)}
    try:
        if journal.hold_for_newer_primary(base_dir, seen):
            _ROLE_CACHE.clear()
            _ops_event(base_dir, {"event": "newer_primary_seen", **seen})
    except Exception as exc:  # noqa: BLE001 - the record and warning still say it
        seen["why"] = f"{why[:150]}; could not hold writes: {exc}"[:200]
    return _outcome(PROBE_NEWER_PRIMARY, role=journal.ROLE_PRIMARY, epoch=epoch,
                    detail=f"primary of epoch {epoch}, not fenced by it: {why}")


def _probe_outcome(result: Mapping[str, Any]) -> str:
    if result.get("fenced"):
        return PROBE_FENCED
    if result.get("error"):
        return PROBE_KEY_UNREADABLE
    found = {str(item.get("outcome")) for item in (result.get("outcomes") or {}).values()}
    return next((name for name in _PROBE_ORDER if name in found), PROBE_ANSWERED)


def _record_probe(base_dir: Path | str, result: Mapping[str, Any], moment: float) -> None:
    """replication/probe.json: when the probe ran and what it found (temp
    file, fsync, rename, directory fsync). Best effort: a probe is never
    failed by its record; a record that cannot be read warns by itself."""
    record = {"at": _utc(moment), "at_epoch": moment, "result": _probe_outcome(result),
              "peers": dict(result.get("outcomes") or {}),
              "problem": None if result.get("fenced") else _probe_problem(result)}
    path = journal.replication_dir(base_dir) / PROBE_FILE
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(record, sort_keys=True).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
        _fsync_directory(path.parent)
    except OSError:
        temp.unlink(missing_ok=True)


def read_probe(base_dir: Path | str) -> dict[str, Any] | None:
    try:
        value = json.loads((journal.replication_dir(base_dir) / PROBE_FILE).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _probe_record_problem(base_dir: Path | str, interval: int,
                          now: float | None = None) -> str | None:
    """What the probe record says is wrong, None when the last probe was
    recent and every peer answered. Missing (once this process has run
    longer than PROBE_STALE_INTERVALS intervals), unreadable or old counts:
    the probe is not running, and nothing fences this box."""
    moment = time.time() if now is None else now
    limit = PROBE_STALE_INTERVALS * max(1, interval)
    path = journal.replication_dir(base_dir) / PROBE_FILE
    try:
        raw = path.read_text()
    except FileNotFoundError:
        if moment - _PROCESS_STARTED > limit:
            return (f"the peer probe has never run here ({path.name} is missing): is the "
                    "daemon running?")
        return None
    except OSError as exc:
        return f"replication/{PROBE_FILE} cannot be read ({exc}): the probe's last run is unknown"
    try:
        record = json.loads(raw)
        at = float(record["at_epoch"])
    except (ValueError, TypeError, KeyError):
        return f"replication/{PROBE_FILE} cannot be read: the probe's last run is unknown"
    if moment - at > limit:
        return (f"the peer probe has not run since {_utc(at)} (more than {limit}s): is the "
                "daemon running?")
    problem = record.get("problem")
    return str(problem)[:400] if problem else None


def probe_status(base_dir: Path | str) -> dict[str, Any]:
    """What GET /admin/replication and ``status`` show of the peer probe:
    whether it is configured, its peers, and its last run (by any process)."""
    answer: dict[str, Any] = {"configured": False, "peers": [], "interval_seconds": None,
                              "last_run_at": None, "last_result": None, "last_peers": None,
                              "problem": None}
    try:
        settings = peer_settings()
    except journal.ReplicationConfigError as exc:
        answer["problem"] = str(exc)
        return answer
    if settings is not None:
        answer.update(configured=True, peers=list(settings.peers),
                      interval_seconds=settings.interval)
    last = read_probe(base_dir)
    if last is not None:
        answer.update(last_run_at=last.get("at"), last_result=last.get("result"),
                      last_peers=last.get("peers"), problem=last.get("problem"))
    if settings is not None:
        answer["problem"] = _probe_record_problem(base_dir, settings.interval)
    return answer


def _probe_problem(result: Mapping[str, Any]) -> str | None:
    if result.get("error"):
        return f"its peer key file cannot be used ({str(result['error'])[:200]})"
    failing = [f"{peer}: {item.get('outcome')}"
               + (f" ({item['detail']})" if item.get("detail") else "")
               for peer, item in (result.get("outcomes") or {}).items()
               if item.get("outcome") not in (PROBE_ANSWERED, PROBE_SPLIT)]
    return "; ".join(failing) or None


def _unfenceable(base_dir: Path | str,
                 env: Mapping[str, str] | None = None) -> tuple[str, str, str] | None:
    """(kind, warning, attention detail) for a primary with active
    replication keys that nothing can fence: no peers configured
    (``no_peers``), or peers whose last probe here could not ask them
    (``probe_failing``). None otherwise (replication off, a follower or a
    fenced box, no active key, no peers with DBBASIC_REPLICATION_NO_PEERS_OK
    =true). Reads only: it creates no file. Never raises."""
    source = os.environ if env is None else env
    try:
        if not journal.settings(source).enabled:
            return None
        peers = peer_settings(source)
    except journal.ReplicationConfigError:
        return None  # the start refuses a bad setting by itself
    if stored_role(base_dir) in (None, journal.ROLE_PRIMARY):
        seen = _state_or_empty(base_dir).get("newer_primary_seen") \
            if stored_role(base_dir) is not None else None
        if isinstance(seen, dict):
            return ("newer_primary",
                    f"{seen.get('peer')} answered that it is the primary of epoch "
                    f"{seen.get('epoch')}, above this box's, but could not fence it "
                    f"({seen.get('why')}). Journalled writes are refused (409 "
                    "newer_primary_seen) until this box is fenced (python -m "
                    "object_replication fence) or a person who knows it is the primary runs "
                    "python -m object_replication confirm-primary --yes",
                    f"{seen.get('peer')} says it is the primary of epoch {seen.get('epoch')}: "
                    "writes held. Fence this box, or run confirm-primary")
    problem = None
    if peers is not None:
        problem = _probe_record_problem(base_dir, peers.interval)
        if problem is None:
            return None
    elif str(source.get(NO_PEERS_OK_ENV, "")).strip().lower() in ("1", "true", "yes", "on"):
        return None
    if str(source.get(FOLLOWER_OF_ENV, "")).strip():
        return None
    if stored_role(base_dir) not in (None, journal.ROLE_PRIMARY):
        return None
    try:
        import object_replication_keys

        active = [key for key in object_replication_keys.list_keys(base_dir=base_dir)
                  if not key.get("revoked_at")]
    except Exception:  # noqa: BLE001 - a damaged key store is reported where it is used
        return None
    if not active:
        return None
    last = max((str(key["last_used_at"]) for key in active if key.get("last_used_at")),
               default=None)
    keys = f"this primary has {len(active)} active replication key(s) (a follower last pulled " \
           f"{last or 'never'})"
    danger = ("so nothing can fence it: if a follower was promoted while it was down, it is "
              "now a second primary taking writes beside the new one. If one was, stop this "
              "box and fence it (python -m object_replication fence)")
    if problem is not None:
        return ("probe_failing",
                f"{keys} and {PEERS_ENV} is set, but its peer probe cannot run: {problem}; "
                f"{danger}. Otherwise fix what the probe names",
                f"the peer probe cannot run ({problem}): nothing fences this primary")
    return ("no_peers",
            f"{keys} but {PEERS_ENV} is not set, {danger}. Otherwise set {PEERS_ENV} and "
            f"{PEER_KEY_FILE_ENV}, or {NO_PEERS_OK_ENV}=true if you fence by hand",
            f"set {PEERS_ENV}: nothing fences this primary if a follower is promoted, so it "
            "could run as a second primary")


def no_peers_warning(base_dir: Path | str, env: Mapping[str, str] | None = None) -> str | None:
    """The warning _unfenceable gives, or None."""
    found = _unfenceable(base_dir, env)
    return found[1] if found else None


def sync_no_peers_attention(base_dir: Path | str, *, log: bool = False) -> str | None:
    """One attention item while _unfenceable holds, none otherwise; with
    ``log``, one ops event per process for each kind and problem. Returns
    the warning. Never raises."""
    found = _unfenceable(base_dir)
    try:
        import object_attention

        if found is None:
            object_attention.remove_system_item(NO_PEERS_ATTENTION_ID, base_dir=base_dir)
        else:
            object_attention.put_system_item(
                NO_PEERS_ATTENTION_ID, base_dir=base_dir,
                label="Replication: cannot be fenced", path="/admin/replication",
                detail=found[2][:200])
    except Exception:  # noqa: BLE001
        pass
    if found is not None and log:
        mark = f"{base_dir}\0{found[0]}\0{found[2]}"
        if mark not in _NO_PEERS_REPORTED:
            _NO_PEERS_REPORTED.add(mark)
            _ops_event(base_dir, {"event": "no_peers", "cause": found[0], "warning": found[1]})
    return found[1] if found else None


_PROBE_REQUESTED: dict[str, float] = {}
PROBE_REQUEST_MIN_SECONDS = 5.0


def request_probe(base_dir: Path | str, *, reason: str) -> bool:
    """Something suggested a higher epoch exists (a pull asked for one):
    one ops event and a peer probe in the background, at most once every
    PROBE_REQUEST_MIN_SECONDS per box. Never fences by itself."""
    key = str(base_dir)
    moment = time.monotonic()
    if moment - _PROBE_REQUESTED.get(key, float("-inf")) < PROBE_REQUEST_MIN_SECONDS:
        return False
    _PROBE_REQUESTED[key] = moment
    _ops_event(base_dir, {"event": "higher_epoch_seen", "reason": reason})
    try:
        if peer_settings() is None:
            return False
    except journal.ReplicationConfigError:
        return False

    def run() -> None:
        with contextlib.suppress(Exception):
            probe_peers(base_dir)

    threading.Thread(target=run, name="replication-probe", daemon=True).start()
    return True


def _print_steps(steps: list[str]) -> None:
    for number, step in enumerate(steps, start=1):
        print(f"  {number}. {step}")


def may_react(base_dir: Path | str, *, row_state: bool = False) -> bool:
    """Whether the daemon may run a reaction now. Asked before each pass and
    before each message or handler, so a box fenced (or promoted, or rejoined)
    while a pass runs stops at the next item. ``row_state``: mail, connectors
    and timed transitions, which a promoted box holds until a person
    releases them (release_row_reactions)."""
    try:
        mode, _why = daemon_mode(base_dir)
        if mode != MODE_PRIMARY:
            return False
        if held_for_newer_primary(base_dir):
            return False  # another primary answered: nothing reacts twice
        if row_state and stored_role(base_dir) is not None:
            return not journal.row_reactions_held(_state_or_empty(base_dir))
        return True
    except Exception:  # noqa: BLE001 - when in doubt, no reaction
        return False


HELD_ATTENTION_ID = "replication_row_reactions_held"


def _held_attention_item(state: Mapping[str, Any] | None) -> dict[str, str] | None:
    if not state or state.get("role") != journal.ROLE_PRIMARY \
            or not journal.row_reactions_held(state):
        return None
    return {"label": "Replication: mail and connectors held",
            "path": "/admin/replication",
            "detail": (f"promoted to epoch {state.get('epoch')}: queued mail, connector work "
                       "and timed transitions wait. Compare them with what the old primary "
                       "did, then run release-reactions")[:200]}


def sync_held_attention(base_dir: Path | str) -> str | None:
    """One attention item while a promotion's row-state reactions are held,
    none otherwise. Never raises (state.json already says it)."""
    try:
        import object_attention

        item = _held_attention_item(journal.read_state(base_dir))
        if item is None:
            changed = object_attention.remove_system_item(HELD_ATTENTION_ID, base_dir=base_dir)
            return "cleared" if changed else None
        written = object_attention.put_system_item(HELD_ATTENTION_ID, base_dir=base_dir, **item)
        return "raised" if written == object_attention.SYSTEM_ITEM_WRITTEN else None
    except Exception:  # noqa: BLE001
        return None


def release_row_reactions(base_dir: Path | str, *, now: float | None = None) -> dict[str, Any]:
    """A person has compared the promoted box's queued mail (and connector
    work) with what the old primary did: start those passes."""
    moment = time.time() if now is None else now
    state = journal.release_row_reactions(base_dir, _utc(moment))
    _ops_event(base_dir, {"event": "row_reactions_released", "epoch": state.get("epoch")})
    sync_held_attention(base_dir)
    return {"role": state.get("role"), "epoch": state.get("epoch"),
            "row_reactions": journal.ROW_REACTIONS_HELD if journal.row_reactions_held(state)
            else journal.ROW_REACTIONS_RUNNING}


def main(argv: list[str] | None = None) -> int:
    """python -m object_replication <leave|promote|fence|rejoin|status>: the
    same acts as the admin routes, for a box whose server is down."""
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="python -m object_replication")
    commands = parser.add_subparsers(dest="command", required=True)
    leave = commands.add_parser(
        "leave", help="leave replication: make this box a standalone primary (not promotion)")
    leave.add_argument("--base-dir", required=True, help="the box's data directory")
    leave.add_argument("--yes", action="store_true",
                       help="do it (without it, only say what would happen)")
    promote_cmd = commands.add_parser(
        "promote", help="make this follower the primary of the next epoch (a person's act)")
    promote_cmd.add_argument("--base-dir", required=True)
    promote_cmd.add_argument("--expected-epoch", type=int, required=True,
                             help="the follower's epoch now (status shows it)")
    promote_cmd.add_argument("--primary-is-stopped", action="store_true",
                             help="you have stopped or cut off the old primary")
    promote_cmd.add_argument("--force", action="store_true",
                             help="promote a follower that is diverged (after looking)")
    fence_cmd = commands.add_parser("fence", help="fence this old primary by hand")
    fence_cmd.add_argument("--base-dir", required=True)
    fence_cmd.add_argument("--epoch", type=int, required=True, help="the new primary's epoch")
    fence_cmd.add_argument("--primary", required=True, help="the new primary's base URL")
    fence_cmd.add_argument("--started-after-seq", type=int, required=True,
                           help="the seq the new primary's epoch started after")
    fence_cmd.add_argument("--chain", default=None,
                           help="the new primary's epoch_chain (its status shows it)")
    fence_cmd.add_argument("--floors", required=True,
                           help="the new primary's epoch_floors, as JSON ('{}' when empty; "
                                "its status shows it)")
    rejoin_cmd = commands.add_parser(
        "rejoin", help="make this fenced box (or a follower) follow the new primary")
    rejoin_cmd.add_argument("--base-dir", required=True)
    rejoin_cmd.add_argument("--primary", required=True)
    rejoin_cmd.add_argument("--force", action="store_true",
                            help="rejoin although the set-aside is not exact (after looking)")
    release_cmd = commands.add_parser(
        "release-reactions", help="start mail, connectors and timed transitions on a promoted box")
    release_cmd.add_argument("--base-dir", required=True)
    release_cmd.add_argument("--set-aside-checked", action="store_true",
                             help="you compared the queued mail with what the old primary sent")
    confirm_cmd = commands.add_parser(
        "confirm-primary", help="drop the hold a newer primary's answer put on writes")
    confirm_cmd.add_argument("--base-dir", required=True)
    confirm_cmd.add_argument("--yes", action="store_true",
                             help="you checked: the peer is not the primary of this data")
    status_cmd = commands.add_parser("status", help="say what replication/state.json says")
    status_cmd.add_argument("--base-dir", required=True)
    args = parser.parse_args(argv)
    if args.command == "confirm-primary":
        if not args.yes:
            print("say --yes: another box answered that it is the primary of a newer epoch; "
                  "if it is, writes here would be lost. Fence this box instead "
                  "(python -m object_replication fence)", file=sys.stderr)
            return 1
        seen = journal.clear_newer_primary(args.base_dir)
        _ROLE_CACHE.clear()
        _ops_event(args.base_dir, {"event": "primary_confirmed", "seen": seen})
        sync_no_peers_attention(args.base_dir)
        print("writes resume" if seen is not None else "nothing was held")
        if seen is not None:
            print(f"the next probe holds again while {seen.get('peer')} still answers as a "
                  f"newer primary: the lasting fix is to remove or correct it in {PEERS_ENV} "
                  "(or fence this box, if that peer is right)")
        return 0
    if args.command == "status":
        role = stored_role(args.base_dir)
        if role == ROLE_UNREADABLE:
            print(unreadable_hint(args.base_dir), file=sys.stderr)
            return 2
        state = _state_or_empty(args.base_dir)
        follower = read_follower_state(args.base_dir) or {}
        print(json.dumps({"state": state, "follower": {
            key: follower.get(key) for key in ("state", "primary", "epoch", "seq", "chain",
                                               "last_ok_at", "last_error")},
            "probe": probe_status(args.base_dir),
            "unfenceable_warning": no_peers_warning(args.base_dir)},
            indent=2, sort_keys=True))
        return 0
    if args.command == "release-reactions":
        if not args.set_aside_checked:
            print("say --set-aside-checked: mail queued on this box may already have been sent "
                  "by the old primary (its 'sent' mark may be in the set-aside); look first",
                  file=sys.stderr)
            return 1
        try:
            result = release_row_reactions(args.base_dir)
        except journal.ReplicationError as exc:
            print(f"release-reactions refused: {exc}", file=sys.stderr)
            return 2
        print(f"row reactions {result['row_reactions']} on epoch {result['epoch']}")
        return 0
    if args.command in ("promote", "fence", "rejoin"):
        try:
            if args.command == "promote":
                result = promote(args.base_dir, expected_epoch=args.expected_epoch,
                                 primary_is_stopped=bool(args.primary_is_stopped),
                                 force=bool(args.force))
                print(f"promoted: primary of epoch {result['epoch']}, continuing after entry "
                      f"{result['started_after_seq']} (chain {result['chain']}). Next:")
                _print_steps(result["next_steps"])
            elif args.command == "fence":
                try:
                    floors = json.loads(args.floors)
                except ValueError as exc:
                    raise ValueError("--floors must be JSON, e.g. '{}'") from exc
                result = fence(args.base_dir, epoch=args.epoch, primary=args.primary,
                               started_after_seq=args.started_after_seq, chain=args.chain,
                               floors=floors)
                aside = result.get("set_aside") or {}
                print(f"fenced by {args.primary} (epoch {args.epoch}); set aside "
                      f"{aside.get('count')} entr(y/ies) in {aside.get('file')}"
                      + ("" if aside.get("exact") else
                         f"; NOT EXACT: {'; '.join(aside.get('problems') or [])}"))
            else:
                result = rejoin(args.base_dir, args.primary, force=bool(args.force))
                print(f"rejoined: a follower of {result['primary']}. Next:")
                _print_steps(result["next_steps"])
        except (PromotionRefused, ValueError, journal.ReplicationError) as exc:
            print(f"{args.command} refused: {exc}", file=sys.stderr)
            return 2
        return 0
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
