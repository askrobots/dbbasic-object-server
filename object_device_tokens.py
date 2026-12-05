"""Per-name device tokens (`ddt_`): a secret that lets one device update one
DNS name and nothing else.

A dynamic-DNS client (a router, a Raspberry Pi, `ddclient`) holds a long-lived
secret and presents it on every update. It must not be a user's session or
API key: a leaked router config would then be the user. A device token is
narrower than both. It authenticates as *nobody* (exactly anonymous rights in
the permission engine) and carries one fact the server vouches for: the DNS
name it was issued for. The object that handles the update reads that name
from `request["_identity"]["device"]["name"]` and decides on it alone.

Posture, the same as object_api_keys:

- Rows live in an owner-only TSV under `identity/` (`0600`), excluded from
  portable backups like the rest of `identity/`.
- Only the hash is stored (`sha256:<hex>`, object_identity.hash_token). The
  raw token exists once, in the issue response.
- Comparison is constant-time (`hmac.compare_digest`).
- Tokens carry a `ddt_` prefix so the auth layer routes them to this module
  and nowhere else: a device token is never looked up as a session and never
  forwarded to an identity source.

What is different from API keys:

- One ACTIVE token per name. Issuing for a name that has one revokes the old
  one in the same write (rotation, no grace period).
- Revoked rows are kept as tombstones, and every row carries `seq`, a
  per-store number bumped on every change.
- `last_used_at` is written, at most once an hour per token.

Replication (object_replication_journal): when `@device_tokens` is named in
DBBASIC_REPLICATION_COLLECTIONS, issue and revoke append one `device_token`
entry per row they change, under `_write_lock` and before the file is
written (journal first, as records are). An entry carries the row's
token_hash, name, owner_user_id, created_at and revoked_at: never the raw
token, never last_used_at, never the store's own seq (both are local, and
`_touch` writes no entry). Lock order: `_write_lock`, then the journal lock.

The name is a fully qualified domain name, normalised the same way on issue
and on check (normalize_name).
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
import tempfile
import threading
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable, Iterator

import object_identity
import object_replication
import object_replication_journal
from object_versions import DEFAULT_DATA_DIR

IDENTITY_DIR = "identity"
DEVICE_TOKENS_FILE = "device_tokens.tsv"
DEVICE_TOKEN_FIELDS = (
    "seq", "token_hash", "name", "owner_user_id", "created_at", "last_used_at", "revoked_at",
    "dns_row_id",
)

TOKEN_PREFIX = "ddt_"
_TOKEN_BYTES = 20  # 160 bits: exactly 32 base32 characters, no padding
_TOKEN_RE = re.compile(r"^ddt_[a-z2-7]{32}$")
LAST_USED_INTERVAL = timedelta(hours=1)

MAX_NAME_LENGTH = 253
_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")

# Check reasons (check_token). Only REASON_OK carries a name.
REASON_OK = "ok"
REASON_MALFORMED = "malformed"
REASON_UNKNOWN = "unknown"
REASON_REVOKED = "revoked"

STREAM = object_replication_journal.DEVICE_TOKENS_STREAM

_FILE_LOCKS: dict[Path, threading.Lock] = {}
_FILE_LOCKS_LOCK = threading.Lock()


class InvalidDeviceTokenError(ValueError):
    """Raised when a device-token request is not usable (a bad name)."""


class DeviceNameLimitReached(Exception):
    """Raised when issuing would give a user more active names than allowed."""


class DeviceNameRefused(PermissionError):
    """Raised when the caller may not manage the name (see issue_token's `may_manage`)."""


@dataclass(frozen=True)
class DeviceTokenRow:
    seq: int
    token_hash: str
    name: str
    owner_user_id: str
    created_at: str
    last_used_at: str
    revoked_at: str
    # With DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names: the id of the dns_names
    # row the token was issued under ("" otherwise). A token is tied to that
    # row, not just the fqdn: delete and recreate the row and it is not the
    # same name any more.
    dns_row_id: str = ""

    @property
    def active(self) -> bool:
        return not self.revoked_at

    @property
    def hash_prefix(self) -> str:
        return hash_prefix_of(self.token_hash)

    def public(self) -> dict[str, str | int | None]:
        """Safe metadata: never the token or its hash."""
        return {
            "name": self.name,
            "owner_user_id": self.owner_user_id or None,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at or None,
            "seq": self.seq,
        }


@dataclass(frozen=True)
class DeviceTokenCheck:
    """The outcome of check_token. `name` is set only when the token is good;
    `hash_prefix` (at most 8 hex characters) is all a log line may carry."""

    name: str | None
    reason: str
    hash_prefix: str
    # Set only with `name`: who issued the token ("" for the admin token) and
    # the stored hash, so a caller can judge the token against another
    # collection (DBBASIC_DEVICE_NAME_OWNERSHIP=dns_names) and revoke exactly
    # this row. The hash never reaches a log or a response.
    owner_user_id: str | None = None
    token_hash: str = ""
    dns_row_id: str = ""


def hash_prefix_of(token_hash: str) -> str:
    return token_hash.partition(":")[2][:8]


def presented_hash_prefix(token: str) -> str:
    """The first 8 hex characters of the hash of whatever was presented: the
    most a log line may say about a token, even a malformed one."""
    digest = hashlib.sha256(str(token).encode("utf-8", "surrogatepass")).hexdigest()
    return digest[:8]


def looks_like_device_token(token: str | None) -> bool:
    """True for anything this box must treat as its own device credential.

    Deliberately wider than a well-formed token (case and surrounding space
    ignored): a mistyped device secret is still a device secret, and it must
    be refused here, never forwarded to an identity source."""
    return isinstance(token, str) and token.strip()[: len(TOKEN_PREFIX)].lower() == TOKEN_PREFIX


def new_token() -> str:
    body = base64.b32encode(secrets.token_bytes(_TOKEN_BYTES)).decode("ascii").rstrip("=").lower()
    return TOKEN_PREFIX + body


def normalize_name(name: object) -> str:
    """The canonical form of a DNS name: stripped, lowercase, no trailing dot,
    each label 1-63 of [a-z0-9-] with no leading or trailing hyphen, at least
    two labels, at most 253 characters.

    ASCII only. An internationalised name must be given in its A-label
    (xn--) form: Python's idna codec is IDNA 2003, which maps straße.de to
    strasse.de and drops some characters, so converting here would claim a
    different real domain than IDNA 2008 registries mean. Every xn-- label
    must decode as punycode and encode back to itself."""
    if not isinstance(name, str) or not name.strip():
        raise InvalidDeviceTokenError("name is required")
    text = name.strip()
    if not text.isascii():
        raise InvalidDeviceTokenError(
            "name must be ASCII: give an internationalised name in its xn-- (A-label) form"
        )
    ascii_name = text.lower()
    if ascii_name.endswith("."):
        ascii_name = ascii_name[:-1]
    if not ascii_name:
        raise InvalidDeviceTokenError("name is required")
    if len(ascii_name) > MAX_NAME_LENGTH:
        raise InvalidDeviceTokenError(f"name must be at most {MAX_NAME_LENGTH} characters")
    labels = ascii_name.split(".")
    if len(labels) < 2:
        raise InvalidDeviceTokenError("name must be a fully qualified domain name (at least two labels)")
    for label in labels:
        if not _LABEL_RE.fullmatch(label):
            raise InvalidDeviceTokenError(_label_problem(label))
        if label.startswith("xn--") and not _valid_a_label(label):
            raise InvalidDeviceTokenError(f"name has a label that is not valid punycode: {label}")
    return ascii_name


MAX_LABEL_LENGTH = 63
_LABEL_RULE = (f"a label (the text between dots) is 1 to {MAX_LABEL_LENGTH} characters of a-z, 0-9 "
               "and hyphens, and does not start or end with a hyphen")


def _label_problem(label: str) -> str:
    """Which label of a name is refused, and the rule it breaks. The answer
    used to be "name is not a valid domain name" for every case, which told
    the owner of a 70-character label neither which part nor what length."""
    if not label:
        return f"name has an empty label (two dots together, or a dot at the start); {_LABEL_RULE}"
    shown = label if len(label) <= 24 else f"{label[:24]}..."
    if len(label) > MAX_LABEL_LENGTH:
        return (f"name has a label that is too long: {shown!r} is {len(label)} characters; "
                f"{_LABEL_RULE}")
    return f"name has a label that is not valid: {shown!r}; {_LABEL_RULE}"


def _valid_a_label(label: str) -> bool:
    """An xn-- label that decodes to a lowercase, printable, non-ASCII
    U-label and encodes back to exactly itself."""
    body = label[4:]
    try:
        decoded = body.encode("ascii").decode("punycode")
        again = decoded.encode("punycode").decode("ascii")
    except (UnicodeError, ValueError):
        return False
    if again != body or decoded.isascii() or decoded != decoded.lower():
        return False
    return not any(unicodedata.category(ch)[0] in {"C", "Z"} for ch in decoded) and "." not in decoded


def device_tokens_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    root = Path(base_dir) / IDENTITY_DIR
    path = root / DEVICE_TOKENS_FILE
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=False))
    except ValueError as exc:
        raise ValueError("Device tokens path escapes identity directory") from exc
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

def name_owner(rows: Iterable[DeviceTokenRow], name: str) -> str | None:
    """Who owns `name`: the owner recorded on its first row ("" when the
    admin token issued it), or None when no token was ever issued for it."""
    first = None
    for row in rows:
        if row.name == name and (first is None or row.seq < first.seq):
            first = row
    return None if first is None else first.owner_user_id


def issue_token(
    name: str,
    owner_user_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    may_manage: Callable[[str | None], bool] | None = None,
    max_active_names: int | None = None,
    owner_is_issuer: bool = False,
    dns_row_id: str = "",
) -> tuple[DeviceTokenRow, str, DeviceTokenRow | None]:
    """Issue a token for `name`. Returns (new row, RAW TOKEN, revoked row or None).

    The raw token is the only time it exists. An active token for the same
    name is revoked in the same write. `owner_user_id` is recorded only when
    the name has no owner yet: the first issuer owns the name. `may_manage`,
    given the current owner (None for a name never issued), decides under the
    store's lock whether this caller may issue; DeviceNameRefused when not.
    With `max_active_names`, DeviceNameLimitReached when the name's owner
    already has that many active names and this is not one of them (a
    rotation never counts twice). With `owner_is_issuer` the row records the
    issuer ("" for the admin) whatever the name's first row says: when another
    collection decides who owns a name, first-issuer inheritance would let a
    token outlive a change of owner.
    """
    # A follower's token store takes the primary's entries only (object_replication).
    object_replication.refuse_follower_write(STREAM)
    normalized = normalize_name(name)
    raw_token = new_token()
    stamp = _format_timestamp(now or _now())
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        _settle_locked(path, base_dir)
        rows = _read_rows(path)
        owner = name_owner(rows, normalized)
        if may_manage is not None and not may_manage(owner):
            raise DeviceNameRefused(normalized)
        if owner_is_issuer:
            new_owner = owner_user_id or ""
        else:
            new_owner = owner if owner is not None else (owner_user_id or "")
        if max_active_names is not None:
            active = {row.name for row in rows if row.active and row.owner_user_id == new_owner}
            if normalized not in active and len(active) >= max_active_names:
                raise DeviceNameLimitReached(normalized)
        seq = _max_seq(rows)
        revoked = None
        changes: list[tuple[DeviceTokenRow | None, DeviceTokenRow | None]] = []
        updated: list[DeviceTokenRow] = []
        for row in rows:
            if row.name == normalized and row.active:
                seq += 1
                before, row = row, replace(row, revoked_at=stamp, seq=seq)
                revoked = row
                changes.append((before, row))
            updated.append(row)
        seq += 1
        new_row = DeviceTokenRow(
            seq=seq,
            token_hash=object_identity.hash_token(raw_token),
            name=normalized,
            owner_user_id=new_owner,
            created_at=stamp,
            last_used_at="",
            revoked_at="",
            dns_row_id=dns_row_id,
        )
        updated.append(new_row)
        changes.append((None, new_row))
        _journalled_write(path, base_dir, changes, updated)
    return new_row, raw_token, revoked


def revoke_token(
    name: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    may_manage: Callable[[str | None], bool] | None = None,
) -> DeviceTokenRow | None:
    """Revoke the active token for `name` (kept as a tombstone). Returns the
    revoked row, or None when there was no active token or `may_manage`
    refuses: the caller cannot tell the two apart."""
    # A follower's token store takes the primary's entries only (object_replication).
    object_replication.refuse_follower_write(STREAM)
    normalized = normalize_name(name)
    stamp = _format_timestamp(now or _now())
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        _settle_locked(path, base_dir)
        rows = _read_rows(path)
        owner = name_owner(rows, normalized)
        # may_manage is asked FIRST, even for a name that never had a token:
        # every caller does the same lookup and gets the same answer, so
        # neither a dns_names outage nor the timing says which names have
        # token history.
        if may_manage is not None and not may_manage(owner):
            return None
        if owner is None:
            return None
        seq = _max_seq(rows)
        revoked = None
        changes: list[tuple[DeviceTokenRow | None, DeviceTokenRow | None]] = []
        updated: list[DeviceTokenRow] = []
        for row in rows:
            if row.name == normalized and row.active:
                seq += 1
                before, row = row, replace(row, revoked_at=stamp, seq=seq)
                revoked = row
                changes.append((before, row))
            updated.append(row)
        if revoked is None:
            return None
        _journalled_write(path, base_dir, changes, updated)
    return revoked


def revoke_where(
    select: Callable[[DeviceTokenRow], bool],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> list[DeviceTokenRow]:
    """Revoke every ACTIVE row `select` picks, in one journalled write, and
    return the revoked rows. `select` runs under the store's lock on the
    current rows (it must be quick and read-only); if it raises, nothing is
    revoked. Used to revoke one token by its hash and for the dns_names sweep.
    """
    # A follower's token store takes the primary's entries only (object_replication).
    object_replication.refuse_follower_write(STREAM)
    stamp = _format_timestamp(now or _now())
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        _settle_locked(path, base_dir)
        rows = _read_rows(path)
        seq = _max_seq(rows)
        revoked: list[DeviceTokenRow] = []
        changes: list[tuple[DeviceTokenRow | None, DeviceTokenRow | None]] = []
        updated: list[DeviceTokenRow] = []
        for row in rows:
            if row.active and select(row):
                seq += 1
                before, row = row, replace(row, revoked_at=stamp, seq=seq)
                revoked.append(row)
                changes.append((before, row))
            updated.append(row)
        if revoked:
            _journalled_write(path, base_dir, changes, updated)
    return revoked


def list_tokens(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    owner_user_id: str | None = None,
) -> list[dict[str, str | int | None]]:
    """Active tokens as safe metadata, oldest first; only `owner_user_id`'s
    names when given."""
    rows = _read_rows(device_tokens_path(base_dir))
    return [
        row.public()
        for row in sorted(rows, key=lambda r: r.seq)
        if row.active and (owner_user_id is None or row.owner_user_id == owner_user_id)
    ]


def read_rows(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[DeviceTokenRow]:
    """Every row, tombstones included, in seq order (for tests and, later,
    replication)."""
    return sorted(_read_rows(device_tokens_path(base_dir)), key=lambda r: r.seq)


def check_token(
    token: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> DeviceTokenCheck:
    """Is `token` a live device token? Never raises for a bad token; raises
    OSError/ValueError when the store cannot be read (the caller fails
    closed). Writes last_used_at at most once an hour per token, best effort.
    """
    text = token if isinstance(token, str) else ""
    prefix = presented_hash_prefix(text)
    if not _TOKEN_RE.fullmatch(text):
        return DeviceTokenCheck(None, REASON_MALFORMED, prefix)
    presented = object_identity.hash_token(text)
    path = device_tokens_path(base_dir)
    rows = _read_rows(path)
    found = None
    for row in rows:
        # Every row is compared, so the time taken does not say where the
        # match was.
        if hmac.compare_digest(row.token_hash, presented):
            found = row
    if found is None:
        return DeviceTokenCheck(None, REASON_UNKNOWN, prefix)
    if not found.active:
        return DeviceTokenCheck(None, REASON_REVOKED, prefix)
    moment = now or _now()
    last = _parse_timestamp(found.last_used_at) if found.last_used_at else None
    # A follower writes nothing to a store it follows, last use included.
    if ((last is None or moment - last >= LAST_USED_INTERVAL)
            and not object_replication.follows(STREAM)):
        _touch(path, presented, moment)
    return DeviceTokenCheck(found.name, REASON_OK, prefix, found.owner_user_id, found.token_hash,
                            found.dns_row_id)


def _touch(path: Path, token_hash: str, moment: datetime) -> None:
    """Record last_used_at; a failed write never decides an answer."""
    stamp = _format_timestamp(moment)
    try:
        with _write_lock(path):
            rows = _read_rows(path)
            seq = _max_seq(rows)
            changed = False
            updated: list[DeviceTokenRow] = []
            for row in rows:
                if row.token_hash == token_hash and row.active:
                    last = _parse_timestamp(row.last_used_at) if row.last_used_at else None
                    if last is None or moment - last >= LAST_USED_INTERVAL:
                        seq += 1
                        row = replace(row, last_used_at=stamp, seq=seq)
                        changed = True
                updated.append(row)
            if changed:
                # last_used_at is local: no journal entry, ever.
                with object_replication_journal.physical_only(STREAM):
                    _write_rows(path, updated)
    except (OSError, ValueError):
        pass


# --- file IO ------------------------------------------------------------------

def _max_seq(rows: Iterable[DeviceTokenRow]) -> int:
    return max((row.seq for row in rows), default=0)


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
    """One writer at a time, across threads and across worker processes:
    rotation must never leave two active tokens for a name. Readers need no
    lock (writes are an atomic rename)."""
    # Lock order: never after the replication journal lock.
    object_replication_journal.refuse_while_holding_journal_lock("the device-token write lock")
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


def _read_rows(path: Path) -> list[DeviceTokenRow]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    rows: list[DeviceTokenRow] = []
    for raw in csv.DictReader(text.splitlines(), delimiter="\t"):
        token_hash = (raw.get("token_hash") or "").strip()
        name = (raw.get("name") or "").strip()
        try:
            seq = int((raw.get("seq") or "").strip())
        except ValueError:
            seq = 0
        if not (token_hash and name):
            continue
        rows.append(DeviceTokenRow(
            seq=seq,
            token_hash=token_hash,
            name=name,
            owner_user_id=(raw.get("owner_user_id") or "").strip(),
            created_at=(raw.get("created_at") or "").strip(),
            last_used_at=(raw.get("last_used_at") or "").strip(),
            revoked_at=(raw.get("revoked_at") or "").strip(),
            dns_row_id=(raw.get("dns_row_id") or "").strip(),
        ))
    return rows


def _write_rows(path: Path, rows: Iterable[DeviceTokenRow]) -> None:
    """Atomic replace. The temp file is created 0600 (mkstemp), never under
    the umask first: the hashes are never readable by anyone else, even
    for a moment. The replication tripwire: with `@device_tokens`
    replicated, only a write that appended its entry (or a local-only one)
    gets past the first line."""
    object_replication_journal.assert_covered(STREAM)
    # The second line on a follower: only an applied entry gets past.
    object_replication.refuse_follower_write(STREAM)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=DEVICE_TOKEN_FIELDS, delimiter="\t")
            writer.writeheader()
            for row in rows:
                writer.writerow({
                    "seq": str(row.seq), "token_hash": row.token_hash, "name": row.name,
                    "owner_user_id": row.owner_user_id, "created_at": row.created_at,
                    "last_used_at": row.last_used_at, "revoked_at": row.revoked_at,
                    "dns_row_id": row.dns_row_id,
                })
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


# --- replication (object_replication_journal) -----------------------------------

def replicated_row(row: DeviceTokenRow) -> dict[str, str]:
    """The fields of a row that replicate: never last_used_at or seq."""
    rep = {"token_hash": row.token_hash, "name": row.name, "owner_user_id": row.owner_user_id,
           "created_at": row.created_at, "revoked_at": row.revoked_at}
    if row.dns_row_id:  # only when set: a box without the mode replicates exactly as before
        rep["dns_row_id"] = row.dns_row_id
    return rep


def _token_body(before: DeviceTokenRow | None, after: DeviceTokenRow | None) -> dict:
    rep_before = replicated_row(before) if before is not None else None
    rep_after = replicated_row(after) if after is not None else None
    token_hash = (after or before).token_hash  # type: ignore[union-attr]
    return {
        "token_hash": token_hash, "before": rep_before, "row": rep_after,
        "before_rev": object_replication_journal.row_rev(rep_before),
        "after_rev": object_replication_journal.row_rev(rep_after),
    }


def _compensating_body(body: dict, seq: int) -> dict:
    return {
        "token_hash": body["token_hash"], "before": body.get("row"), "row": body.get("before"),
        "before_rev": body.get("after_rev", ""), "after_rev": body.get("before_rev", ""),
        "compensates": seq,
    }


def _journalled_write(path: Path, base_dir: Path | str,
                      changes: list[tuple[DeviceTokenRow | None, DeviceTokenRow | None]],
                      rows: list[DeviceTokenRow]) -> None:
    """Write ``rows``; with the stream replicated, append one entry per
    changed row first, and undo what did not land if the write raises."""
    journal = object_replication_journal
    if not journal.is_replicated(STREAM):
        _write_rows(path, rows)
        return
    bodies = [_token_body(before, after) for before, after in changes]
    if len(bodies) > 1:
        for index, body in enumerate(bodies):
            body["part"] = [index, len(bodies)]
    entries = journal.append(base_dir, [(STREAM, journal.KIND_DEVICE_TOKEN, body)
                                        for body in bodies])
    try:
        with journal.recording(STREAM):
            _write_rows(path, rows)
    except BaseException:
        try:
            _settle_batch(path, entries[-1], base_dir)
            journal.mark_settled(base_dir, STREAM, entries[-1]["seq"])
        except Exception as exc:  # noqa: BLE001 - the write's own error is the one to raise
            import sys

            print(f"[dbbasic] replication: could not settle entry {entries[-1]['seq']} after a "
                  f"failed device-token write ({exc}); the next write settles it",
                  file=sys.stderr, flush=True)
        raise
    journal.mark_settled(base_dir, STREAM, entries[-1]["seq"])


def _settle_batch(path: Path, entry: dict, base_dir: Path | str) -> str:
    """Undo what never landed of the batch ``entry`` belongs to (or that it
    compensates). Never applies an entry. Write lock held."""
    journal = object_replication_journal
    original, done = journal.batch_to_settle(base_dir, STREAM, entry, key="token_hash")
    stored = {row.token_hash: row for row in _read_rows(path)}
    compensations: list[dict] = []
    outcome = "current"
    for item in original:
        body = item.get("body") or {}
        if item.get("kind") != journal.KIND_DEVICE_TOKEN:
            continue
        key = str(body.get("token_hash") or "")
        if (item["seq"], key) in done:
            continue
        row = stored.get(key)
        have = journal.row_rev(replicated_row(row)) if row is not None else ""
        if have == body.get("after_rev", ""):
            continue
        if have == body.get("before_rev", ""):
            compensations.append(_compensating_body(body, item["seq"]))
            continue
        journal.report_divergence(base_dir, STREAM, item, hash_prefix_of(key), have)
        outcome = "diverged"
    if compensations:
        if len(compensations) > 1:
            for index, body in enumerate(compensations):
                body["part"] = [index, len(compensations)]
        written = journal.append(base_dir, [(STREAM, journal.KIND_DEVICE_TOKEN, body)
                                            for body in compensations])
        if outcome != "diverged":
            journal.mark_settled(base_dir, STREAM, written[-1]["seq"])
        if outcome == "current":
            outcome = "compensated"
    return outcome


def _settle_locked(path: Path, base_dir: Path | str, *, force: bool = False) -> str:
    journal = object_replication_journal
    if not force and not journal.is_replicated(STREAM):
        return "off"
    entry = journal.newest_unsettled(base_dir, STREAM)
    if journal.finish_restore_if_flagged(base_dir):
        entry = journal.newest_unsettled(base_dir, STREAM)
    if entry is None:
        return "none"
    outcome = _settle_batch(path, entry, base_dir)
    if outcome != "diverged":  # a divergence is reported again by every settle
        journal.mark_settled(base_dir, STREAM, entry["seq"])
    return outcome


def journal_settle(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> str:
    """object_replication_journal.settle_tail for the token store."""
    if not object_replication_journal.is_replicated(STREAM):
        return "off"
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        return _settle_locked(path, base_dir)


def journal_checkpoint(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict | None:
    """object_replication_journal.checkpoint_stream for the token store
    (whether or not this process journals it)."""
    if not object_replication_journal.enabled():
        return None
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        if _settle_locked(path, base_dir, force=True) == "diverged":
            raise object_replication_journal.JournalDivergedError(
                "@device_tokens: the newest journal batch matches neither side of the store; "
                "not checkpointed (see the replication ops events)")
        return object_replication_journal.write_checkpoint(base_dir, STREAM)


REPLICATED_FIELDS = (*object_replication_journal.TOKEN_FIELDS, "dns_row_id")


def replication_snapshot(*, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict:
    """Every row of the token store, tombstones included, exactly as of one
    journal entry: {"epoch", "seq", "chain", "fields", "records"}
    (GET /replication/snapshot?collection=@device_tokens).

    Taken under the store's write lock, after settling the newest batch, for
    the reasons object_records.replication_snapshot gives. Rows are
    replicated_row: the hash and the tombstone, never a raw token (the
    store holds none), never last_used_at or the store's own seq. Sorted by
    token_hash. JournalDivergedError when the store matches neither side of
    its newest batch."""
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        if _settle_locked(path, base_dir) == "diverged":
            raise object_replication_journal.JournalDivergedError(
                "@device_tokens: the newest journal batch matches neither side of the store; "
                "no snapshot (see the replication ops events)")
        head = object_replication_journal.bounds(base_dir)
        rows = sorted(_read_rows(path), key=lambda row: row.token_hash)
    return {"epoch": head["epoch"], "seq": head["head_seq"], "chain": head["head_hash"],
            "fields": list(REPLICATED_FIELDS), "records": [replicated_row(row) for row in rows]}


def replication_digest(*, base_dir: Path | str = DEFAULT_DATA_DIR, settle: bool = True) -> dict:
    """{"seq", "count", "hash"}: object_replication_journal.token_digest with
    the journal head at that moment, both under the store's write lock
    (GET /replication/digest). ``settle`` as object_records.replication_digest."""
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        if settle:
            _settle_locked(path, base_dir)
        head = object_replication_journal.bounds(base_dir)
        digest = object_replication_journal.token_digest(base_dir)
    return {"seq": head["head_seq"], "count": digest["count"], "hash": digest["hash"]}


def write_replayed_rows(rows: Iterable[dict[str, str]], *,
                        base_dir: Path | str = DEFAULT_DATA_DIR) -> None:
    """A replay's token store (object_replication_journal.replay_into, inside
    ``applying``): the replicated fields, a fresh local seq, no last use."""
    ordered = sorted(rows, key=lambda rep: (rep.get("created_at", ""), rep.get("token_hash", "")))
    _write_rows(device_tokens_path(base_dir), [
        DeviceTokenRow(seq=number, token_hash=rep["token_hash"], name=rep["name"],
                       owner_user_id=rep.get("owner_user_id", ""),
                       created_at=rep.get("created_at", ""), last_used_at="",
                       revoked_at=rep.get("revoked_at", ""), dns_row_id=rep.get("dns_row_id", ""))
        for number, rep in enumerate(ordered, start=1)
    ])


# --- a follower's writers (object_replication) --------------------------------------
#
# The only writes a follower takes to a token store it follows: the primary's
# entries and its snapshot. Storage level: no name rule, no ownership check,
# no limit. The local fields (seq, last_used_at) stay this box's own. A row
# revoked here is never made active again by the primary's word, except by
# an entry that undoes the primary's own unfinished revoke (``compensates``).


def _row_from_replicated(rep: dict[str, str], *, seq: int, last_used_at: str) -> DeviceTokenRow:
    return DeviceTokenRow(seq=seq, token_hash=rep["token_hash"], name=rep["name"],
                          owner_user_id=rep.get("owner_user_id", ""),
                          created_at=rep.get("created_at", ""), last_used_at=last_used_at,
                          revoked_at=rep.get("revoked_at", ""),
                          dns_row_id=rep.get("dns_row_id", ""))


def apply_replicated_token(token_hash: str, row: dict[str, str] | None, *, before_rev: str,
                           after_rev: str, compensation: bool = False,
                           base_dir: Path | str = DEFAULT_DATA_DIR,
                           check_only: bool = False) -> tuple[str, str]:
    """Store one device_token entry (object_replication.apply_entry): as a
    record entry, keyed by token_hash. Returns (outcome, local rev before):
    "present", "applied" or "diverged" (nothing written). A locally revoked
    row that the entry would make active again is a divergence."""
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        rows = _read_rows(path)
        found = next((item for item in rows if item.token_hash == token_hash), None)
        local_rev = object_replication_journal.row_rev(
            replicated_row(found) if found is not None else None)
        if local_rev == after_rev:
            return "present", local_rev
        if local_rev != before_rev:
            return "diverged", local_rev
        if (found is not None and found.revoked_at and not compensation
                and (row is None or not row.get("revoked_at"))):
            return "diverged", local_rev
        if check_only:  # a promotion's question; nothing is written
            return "absent", local_rev
        if row is None:
            updated = [item for item in rows if item.token_hash != token_hash]
        elif found is None:
            updated = [*rows, _row_from_replicated(row, seq=_max_seq(rows) + 1, last_used_at="")]
        else:
            updated = [
                _row_from_replicated(row, seq=_max_seq(rows) + 1, last_used_at=item.last_used_at)
                if item.token_hash == token_hash else item
                for item in rows
            ]
        with object_replication_journal.applying(STREAM):
            _write_rows(path, updated)
        return "applied", local_rev


def replace_replicated_rows(rows: Iterable[dict[str, str]], *,
                            base_dir: Path | str = DEFAULT_DATA_DIR) -> None:
    """A follower's reseed: the store becomes the primary's snapshot. A row
    already revoked here stays revoked (and keeps its revoked_at); last use
    stays this box's own."""
    path = device_tokens_path(base_dir)
    with _write_lock(path):
        local = {item.token_hash: item for item in _read_rows(path)}
        ordered = sorted(rows, key=lambda rep: (rep.get("created_at", ""), rep["token_hash"]))
        updated = []
        for number, rep in enumerate(ordered, start=1):
            mine = local.get(rep["token_hash"])
            rep = dict(rep)
            if mine is not None and mine.revoked_at and not rep.get("revoked_at"):
                rep["revoked_at"] = mine.revoked_at
            updated.append(_row_from_replicated(
                rep, seq=number, last_used_at=mine.last_used_at if mine is not None else ""))
        with object_replication_journal.applying(STREAM):
            _write_rows(path, updated)
