"""File-backed identity sessions for DBBASIC permission checks."""

from __future__ import annotations

import csv
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple

import object_ids
import object_permissions
import object_secret_mentions
from object_versions import DEFAULT_DATA_DIR

_LOG = logging.getLogger("dbbasic.object_identity")

IDENTITY_DIR = "identity"
SESSIONS_FILE = "sessions.tsv"
ACCOUNTS_FILE = "accounts.tsv"
USERS_FILE = "users.tsv"
DEFAULT_SESSION_TTL_SECONDS = 24 * 60 * 60
MAX_SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
ACTIVE_STATUS = "active"
DISABLED_STATUS = "disabled"
# A self-registered user who has not yet confirmed their email address. Like
# "disabled", it is not active: no login, no session (every gate checks
# is_active()). object_signup moves it to "active" when the emailed link is used.
PENDING_STATUS = "pending"
ALLOWED_STATUSES = frozenset({ACTIVE_STATUS, DISABLED_STATUS, PENDING_STATUS})

# What a credential's owner looks like to the resolvers (user_standing).
#
# A session or API key names a user id; whether it still authenticates depends
# on that user's row in users.tsv, read on every request (stat-cached, so a
# status change made by any process is seen on the next request).  This was
# added after a disabled user's existing API key, a NEW key minted for them,
# and their existing sessions all kept answering 200: status was checked only
# when a session was minted, never when a credential was presented.
#
# Three answers, not two, because the registry deliberately allows sessions
# for user ids it has never heard of (admin-minted gateway sessions; see
# DBBASIC_REQUIRE_KNOWN_IDENTITY_USERS, which callers pass as
# require_known_user to refuse those too):
#   active   - a parseable row whose status is exactly "active"
#   inactive - any other row for that id: disabled, pending, a status this
#              code does not know, an empty one, or a row that fails to parse
#              (fail closed: a hand-edited "suspended" must not read as absent,
#              because absent means "allowed" for ad hoc sessions)
#   absent   - no row at all
STANDING_ACTIVE = "active"
STANDING_INACTIVE = "inactive"
STANDING_ABSENT = "absent"
ACCOUNT_FIELDS = (
    "account_id",
    "name",
    "status",
    "subscriptions",
    "created_at",
    "updated_at",
)
USER_FIELDS = (
    "user_id",
    "account_id",
    "email",
    "display_name",
    "status",
    "roles",
    "subscriptions",
    "created_at",
    "updated_at",
    # The identity source (object_identity_sources, e.g. "http_verify") this
    # local user is the same person as. Empty -- the default -- means the
    # row is local only: a remote identity naming this user id is refused,
    # because the upstream's numeric ids and this registry's ids share the
    # u_<id>_ namespace, roles and grants. Set by an operator only.
    "identity_source",
)
SESSION_FIELDS = (
    "session_id",
    "token_hash",
    "user_id",
    "account_id",
    "roles",
    "subscriptions",
    "label",
    "created_at",
    "expires_at",
    "revoked_at",
    "roles_from",
)
# Where a session's roles, subscriptions and account come from on each
# request (IdentitySession.roles_from; the name predates the last two).  A
# session never carries more than its user currently has: they are read from
# users.tsv (and the user's account row in accounts.tsv, for its
# subscriptions) when the session is presented, not only when it is minted.
#   user    - minted from a registered user's own row, nothing given
#             explicitly: the session has the user's CURRENT roles, account and
#             subscriptions (the user's own plus their account's, while that
#             account is active), so a change applies on the next request.  The
#             user's row going away ends the session.
#   session - minted for a registered user with roles or subscriptions given
#             explicitly (the admin route): the session keeps its stored roles
#             and subscriptions less any the user no longer has, and its
#             account only while the user is still in it.  The user's row going
#             away ends the session.
#   ""      - a row written before this column existed, or a session minted
#             for a user id with no row (an ad hoc gateway session): while the
#             user has a row, capped like "session"; with no row, the stored
#             values, as before (nothing to compare them with).
ROLES_FROM_USER = "user"
ROLES_FROM_SESSION = "session"
_ROLES_FROM_VALUES = frozenset({"", ROLES_FROM_USER, ROLES_FROM_SESSION})

_LEGACY_SESSION_ID_RE = re.compile(r"^sess_[A-Za-z0-9_-]{12,96}$")
_IDENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
# What set_account_subscriptions accepts (validate_subscription_names).
MAX_ACCOUNT_SUBSCRIPTIONS = 64
MAX_SUBSCRIPTION_NAME_LENGTH = 64
_SUBSCRIPTION_NAME_RE = re.compile(
    rf"^[A-Za-z0-9][A-Za-z0-9_.:@+-]{{0,{MAX_SUBSCRIPTION_NAME_LENGTH - 1}}}$"
)
_FILE_LOCKS: dict[Path, threading.Lock] = {}
_FILE_LOCKS_LOCK = threading.Lock()

# Parsed-session cache, one entry per sessions file.  Entries are keyed on the
# file's stat signature and dropped by _write_sessions.  See _sessions_snapshot.
_SESSION_CACHE: dict[str, tuple[tuple[int, int, int, int], "_SessionSnapshot"]] = {}
_SESSION_CACHE_LOCK = threading.Lock()
_SESSION_CACHE_GENERATION = 0
_SESSION_CACHE_MAX_PATHS = 64
# A file whose mtime is younger than this when we parse it is not cached: a
# same-size rewrite inside the filesystem's timestamp granularity would be
# indistinguishable by stat.  Comfortably above coarse (4-10 ms) granularities.
# "Young" is judged by the newer of mtime and ctime: a writer can set mtime back
# (os.utime, rsync -t, cp -p), but cannot set ctime, which is the kernel's own
# record of the last change and moves in the same coarse ticks.
_SESSION_CACHE_RACY_NS = 50_000_000

# The same stat-signature scheme for users.tsv, holding only user_id ->
# UserRecord, and for accounts.tsv, holding account_id -> AccountRecord (one
# entry per file path).  Every authenticated request asks it (user_standing,
# resolve_session_token), so it must not re-parse an unchanged file; it must
# also never answer from a parse of a file that has since changed, here or in
# another process.
_STANDING_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
_STANDING_CACHE_LOCK = threading.Lock()
_STANDING_CACHE_GENERATION = 0


class UserRecord(NamedTuple):
    """What a credential's owner holds now, from users.tsv (see user_record).

    roles and subscriptions are None for a row that does not parse:
    inactive, and nothing to read them from.
    """

    active: bool
    roles: tuple[str, ...] | None
    account_id: str | None = None
    subscriptions: tuple[str, ...] | None = None
    # The identity source the row is linked to (USER_FIELDS), or None.
    identity_source: str | None = None
    # Set when the id has several rows that parse and name different
    # accounts (an empty account_id counts as one): every account named,
    # sorted, "" for none.  account_id is then None, and member_account
    # refuses the user (ACCOUNT_ROWS_CONFLICTING).
    conflicting_accounts: tuple[str, ...] = ()


class AccountRecord(NamedTuple):
    """An account's current standing and subscriptions, from accounts.tsv.

    parsed is False for a row that does not parse: inactive, so its users are
    refused, but their credentials are not ended (it may be a typo being fixed).
    """

    active: bool
    subscriptions: tuple[str, ...]
    parsed: bool = True


class SessionNotFoundError(LookupError):
    """Raised when a session id does not exist."""


class AccountNotFoundError(LookupError):
    """Raised when an account id does not exist."""


class UserNotFoundError(LookupError):
    """Raised when a user id does not exist."""


class AccountSessionsNotEndedError(RuntimeError):
    """The account was disabled but its users' sessions could not be ended.

    Deliberately not an OSError/ValueError: callers treat those as "nothing
    changed", and here something did.  The account IS disabled, so every
    request from its users is already refused (resolve_session_token reads
    the account's status on each one); what failed is marking the sessions
    revoked, which is what keeps them from coming back on re-enable.
    Disabling again retries it.
    """

    def __init__(self, account_id: str, cause: BaseException) -> None:
        super().__init__(
            f"Account {account_id} was disabled, but its users' existing sessions could not "
            f"be ended ({cause}). They are refused while the account is disabled; disable it "
            "again to retry before re-enabling it."
        )
        self.account_id = account_id


ACCOUNT_ROW_MISSING = "missing"
ACCOUNT_ROW_UNPARSED = "unparsed"
ACCOUNT_ROWS_CONFLICTING = "conflicting"


class AccountUnusableError(ValueError):
    """A registered user's row names an account whose row is missing or broken.

    Fail closed: such a user cannot sign in, and their sessions and API keys
    are refused (member_account).  It used to be the opposite for a missing
    row, which "refused nobody": deleting an account's row, or losing
    accounts.tsv, left its members signed in as if the account were fine.
    Nothing is ended or deleted, so restoring the row restores them.

    reason is ACCOUNT_ROW_MISSING (no row for the id, or no accounts.tsv at
    all), ACCOUNT_ROW_UNPARSED (a row, or one of several rows, for the id
    that does not parse) or ACCOUNT_ROWS_CONFLICTING (the user has several
    rows in users.tsv naming different accounts; account_id is then those
    ids joined with "," and "(none)" for a row naming none).  A ValueError
    so that a caller that does not know it refuses with a 400/401, never a
    500 or a session.
    """

    def __init__(self, user_id: str, account_id: str, reason: str) -> None:
        if reason == ACCOUNT_ROWS_CONFLICTING:
            message = f"User {user_id} has rows in users.tsv naming different accounts: {account_id}"
        else:
            detail = "has no row" if reason == ACCOUNT_ROW_MISSING else "has a row that does not parse"
            message = f"Account {account_id} of user {user_id} {detail} in accounts.tsv"
        super().__init__(message)
        self.user_id = user_id
        self.account_id = account_id
        self.reason = reason


class InvalidSessionPayloadError(ValueError):
    """Raised when a session payload is not usable."""


class InvalidIdentityPayloadError(ValueError):
    """Raised when a user or account payload is not usable."""


class LeftoverCredentialsError(InvalidIdentityPayloadError):
    """Credentials are already stored under the user id being created, with no user behind them.

    A password (credentials.tsv), sessions still signed in (sessions.tsv) or
    API keys (api_keys.tsv), left by a user removed from users.tsv by hand,
    or by a create that stopped half way. The new user would sign in with
    that password, and whoever holds those session tokens or keys would be
    signed in as the new user from the moment its row appears."""

    def __init__(self, user_id: str, *, password: bool, sessions: int, api_keys: int) -> None:
        found = []
        if password:
            found.append("a password")
        if sessions:
            found.append(f"{sessions} session(s) still signed in")
        if api_keys:
            found.append(f"{api_keys} API key(s)")
        remedy = (
            f"remove the old password first (object_identity_cli remove-password --user-id {user_id})"
            if password and not sessions and not api_keys
            else f"clear them first (object_identity_cli clear-leftovers --user-id {user_id})"
        )
        super().__init__(
            f"Credentials are already stored for user id {user_id}, which has no user (left from a removed "
            f"user or an interrupted create): {', '.join(found)}. The new user would inherit them, so nothing "
            f"was created. Choose another user id, or {remedy}."
        )
        self.user_id = user_id
        self.password = password
        self.sessions = sessions
        self.api_keys = api_keys


# The name from when only a leftover password was checked.
LeftoverPasswordError = LeftoverCredentialsError


@dataclass(frozen=True)
class IdentityAccount:
    """A local account/tenant identity."""

    account_id: str
    name: str
    status: str
    subscriptions: tuple[str, ...]
    created_at: str
    updated_at: str

    def public_payload(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "name": self.name,
            "status": self.status,
            "subscriptions": list(self.subscriptions),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def is_active(self) -> bool:
        return self.status == ACTIVE_STATUS


@dataclass(frozen=True)
class IdentityUser:
    """A local user identity used to mint permission subjects."""

    user_id: str
    account_id: str | None
    email: str | None
    display_name: str
    status: str
    roles: tuple[str, ...]
    subscriptions: tuple[str, ...]
    created_at: str
    updated_at: str
    identity_source: str | None = None

    def public_payload(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "account_id": self.account_id,
            "email": self.email,
            "display_name": self.display_name,
            "status": self.status,
            "roles": list(self.roles),
            "subscriptions": list(self.subscriptions),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "identity_source": self.identity_source,
        }

    def is_active(self) -> bool:
        return self.status == ACTIVE_STATUS


@dataclass(frozen=True)
class IdentitySession:
    """A stored identity session without its raw token."""

    session_id: str
    token_hash: str
    user_id: str
    account_id: str | None
    roles: tuple[str, ...]
    subscriptions: tuple[str, ...]
    label: str
    created_at: str
    expires_at: str
    revoked_at: str | None = None
    roles_from: str = ""

    def is_active(self, now: datetime | None = None) -> bool:
        if self.revoked_at:
            return False
        expires_at = _parse_timestamp(self.expires_at)
        return expires_at > (now or _now())

    def subject(self) -> object_permissions.PermissionSubject:
        return object_permissions.PermissionSubject(
            user_id=self.user_id,
            account_id=self.account_id,
            roles=self.roles,
            subscriptions=self.subscriptions,
        )

    def public_payload(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "user_id": self.user_id,
            "account_id": self.account_id,
            "roles": list(self.roles),
            "subscriptions": list(self.subscriptions),
            "label": self.label,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "active": self.is_active(),
        }


def sessions_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the validated session TSV path."""
    return _identity_path(SESSIONS_FILE, base_dir=base_dir)


def accounts_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the validated account TSV path."""
    return _identity_path(ACCOUNTS_FILE, base_dir=base_dir)


def users_path(base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return the validated user TSV path."""
    return _identity_path(USERS_FILE, base_dir=base_dir)


def create_account(
    payload: Mapping[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create an account and return its public payload."""
    created_at = _format_timestamp(now or _now())
    account = IdentityAccount(
        account_id=_identity_id(payload.get("account_id"), "account_id", prefix="acct"),
        name=_optional_text(payload.get("name"), "name") or "",
        status=_status(payload.get("status")),
        subscriptions=_string_tuple(payload.get("subscriptions", ()), "subscriptions"),
        created_at=created_at,
        updated_at=created_at,
    )

    path = accounts_path(base_dir)
    with _file_lock(path):
        accounts = _read_accounts(path)
        if any(existing.account_id == account.account_id for existing in accounts):
            raise InvalidIdentityPayloadError(f"Account already exists: {account.account_id}")
        accounts.append(account)
        _write_accounts(path, accounts)

    return account.public_payload()


def list_accounts(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """Return all accounts."""
    return [account.public_payload() for account in _read_accounts(accounts_path(base_dir))]


def get_account(
    account_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Return one account payload."""
    return _find_account(account_id, base_dir=base_dir).public_payload()


def set_account_status(
    account_id: str,
    status: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Disable or re-enable an account; return it and how many sessions ended.

    While an account is not active, every session and API key of its users
    (users.tsv rows naming it) is refused on each request (resolve_session_token,
    object_api_keys.resolve_api_key) and none of them can sign in.  Leaving
    "active" also ends (marks revoked) every session of its users, and every
    session minted naming the account, so re-enabling does not bring them back.
    API keys are deliberately kept: they are refused while the account is
    disabled and work again, unchanged, once it is re-enabled -- deleting them
    would break a customer's integrations for good over a mistaken or
    temporary disable.  A billing lapse is not a disable: remove the account's
    subscription instead (docs/permissions-model.md).

    The status is written first, then the sessions are ended, so a failure
    between the two leaves the account disabled with its sessions refused,
    never enabled with sessions half gone.  That failure raises
    AccountSessionsNotEndedError (not OSError/ValueError: the status did
    change); disabling again retries.  Idempotent.
    """
    if not isinstance(status, str) or not status.strip():
        raise InvalidIdentityPayloadError("status is required")
    new_status = _status(status)
    normalized = _identity_id(account_id, "account_id")
    path = accounts_path(base_dir)
    updated_at = _format_timestamp(now or _now())
    with _file_lock(path):
        fieldnames, rows, matching = _account_rows_for(path, normalized)
        for row in matching:
            row["status"] = new_status
            row["updated_at"] = updated_at
        found = _parsed_account_row(matching[0], normalized)
        _write_account_rows(path, fieldnames, rows)

    sessions_revoked = 0
    if new_status != ACTIVE_STATUS:
        try:
            members = {
                user_id
                for user_id, record in _user_standings(users_path(base_dir)).items()
                if record.account_id == normalized
            }
            sessions_revoked = _revoke_sessions_where(
                lambda session: session.user_id in members or session.account_id == normalized,
                base_dir=base_dir,
                now=now,
            )
        except (OSError, ValueError) as exc:
            raise AccountSessionsNotEndedError(normalized, exc) from exc
    return {"account": found.public_payload(), "sessions_revoked": sessions_revoked}


def set_account_subscriptions(
    account_id: str,
    subscriptions: Any,
    *,
    actor: str,
    actor_method: str,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Replace an account's subscriptions; return the account, before and after.

    The supported way to change what an account pays for (billing): the
    whole list is given, not a delta, so a retry is harmless.  subscriptions
    must be a list of names (validate_subscription_names: at most
    MAX_ACCOUNT_SUBSCRIPTIONS, each a plain name of at most
    MAX_SUBSCRIPTION_NAME_LENGTH characters, no duplicates); an empty list
    removes them all, which is how a billing lapse is recorded.

    Nothing is revoked or ended.  Sessions read the account's row on every
    request (resolve_session_token, _current_subscriptions), so the change
    applies to every signed-in member on their next request.  API keys never
    carry the account's subscriptions (only the user's own), so they are not
    affected either way.

    Written atomically (temp file and rename, under the accounts lock), as
    raw rows so a row that does not parse is never dropped; a target row that
    does not parse is refused ("fix it by hand") and nothing is written.  An
    unchanged list writes nothing.  Every call that reaches the store appends
    one ops `auth` line, event account_subscriptions_set, naming the account,
    the actor and actor_method, with the list before and after, so any caller
    (the route, the CLI, a billing integration calling this) is audited.
    The ops line is best effort: the change has already been made.
    """
    actor_text = _required_text(actor, "actor")
    method_text = _required_text(actor_method, "actor_method")
    new = validate_subscription_names(subscriptions)
    normalized = _identity_id(account_id, "account_id")
    path = accounts_path(base_dir)
    updated_at = _format_timestamp(now or _now())
    with _file_lock(path):
        fieldnames, rows, matching = _account_rows_for(path, normalized)
        # Every row for the id is rewritten (a duplicate row is read as the
        # intersection of its rows' subscriptions: _parse_account_records),
        # so every one must parse; "before" is what the resolvers saw.
        held = [_parsed_account_row(row, normalized).subscriptions for row in matching]
        old = tuple(name for name in held[0] if all(name in other for other in held[1:]))
        changed = any(names != new for names in held)
        if changed:
            encoded = json.dumps(list(new), separators=(",", ":"))
            for row in matching:
                row["subscriptions"] = encoded
                row["updated_at"] = updated_at
            _write_account_rows(path, fieldnames, rows)
        found = _parsed_account_row(matching[0], normalized)
    _append_ops_event(
        "account_subscriptions_set",
        identifier=normalized,
        user_id=actor_text,
        auth_method=method_text,
        label=f"before={','.join(old) or '-'} after={','.join(new) or '-'}",
        before=list(old),
        after=list(new),
        changed=changed,
        base_dir=base_dir,
    )
    return {
        "account": found.public_payload(),
        "before": list(old),
        "after": list(new),
        "changed": changed,
    }


def validate_subscription_names(value: Any) -> tuple[str, ...]:
    """A list of subscription names as set_account_subscriptions accepts it.

    A JSON list (or tuple) of strings, at most MAX_ACCOUNT_SUBSCRIPTIONS of
    them, each matching _SUBSCRIPTION_NAME_RE (a letter or digit, then
    letters, digits and _ . : @ + -, at most MAX_SUBSCRIPTION_NAME_LENGTH in
    all: no spaces, commas or control characters, so a name reads the same
    in a policy principal, a CSV header and the CLI), with no duplicates.
    Raises InvalidIdentityPayloadError, naming the first problem.
    """
    if not isinstance(value, (list, tuple)):
        raise InvalidIdentityPayloadError("subscriptions must be a list of names")
    if len(value) > MAX_ACCOUNT_SUBSCRIPTIONS:
        raise InvalidIdentityPayloadError(
            f"subscriptions has {len(value)} names; at most {MAX_ACCOUNT_SUBSCRIPTIONS} are allowed"
        )
    seen: set[str] = set()
    for name in value:
        if not isinstance(name, str):
            raise InvalidIdentityPayloadError("subscriptions must be a list of names")
        if not _SUBSCRIPTION_NAME_RE.fullmatch(name):
            raise InvalidIdentityPayloadError(
                "each subscription name must be 1-"
                f"{MAX_SUBSCRIPTION_NAME_LENGTH} characters: a letter or digit, then letters, "
                "digits and _ . : @ + -"
            )
        if name in seen:
            raise InvalidIdentityPayloadError(f"subscriptions lists {name} twice")
        seen.add(name)
    return tuple(value)


def _account_rows_for(
    path: Path, account_id: str
) -> tuple[list[str], list[dict[str, Any]], list[dict[str, Any]]]:
    """(fieldnames, every row, the rows for account_id) of accounts.tsv, raw.

    Edited as raw rows and written back whole (_write_account_rows): a
    rewrite through _read_accounts would silently drop every row that does
    not parse.  Raises AccountNotFoundError when no row names the id.  The
    caller holds the accounts lock.
    """
    fieldnames: list[str] = list(ACCOUNT_FIELDS)
    rows: list[dict[str, Any]] = []
    if path.exists():
        with path.open(newline="") as handle:
            reader = csv.DictReader(handle, delimiter="\t")
            fieldnames += [name for name in reader.fieldnames or () if name not in fieldnames]
            for row in reader:
                if row:
                    row.pop(None, None)
                    rows.append(row)
    matching = [
        row for row in rows
        if isinstance(row.get("account_id"), str) and row["account_id"].strip() == account_id
    ]
    if not matching:
        raise AccountNotFoundError(f"Account not found: {account_id}")
    return fieldnames, rows, matching


def _parsed_account_row(row: Mapping[str, Any], account_id: str) -> IdentityAccount:
    try:
        return _account_from_row(row)
    except (InvalidIdentityPayloadError, ValueError, TypeError, AttributeError) as exc:
        raise InvalidIdentityPayloadError(
            f"The accounts.tsv row for {account_id} does not parse ({exc}); fix it by hand"
        ) from exc


def _append_ops_event(event: str, *, base_dir: Path | str, **details: Any) -> None:
    """One ops `auth` line from this module, best effort (as object_server's)."""
    import object_correlation
    import object_ops_log

    try:
        object_ops_log.append_event(
            object_ops_log.AUTH,
            {"event": event, **details, "correlation_id": object_correlation.current_correlation_id()},
            base_dir=base_dir,
        )
    except (OSError, ValueError):
        pass


def account_record(
    account_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> AccountRecord | None:
    """The account's current standing and subscriptions, or None for no id or no row.

    Stat-cached like user_record.  Raises OSError when accounts.tsv exists
    but cannot be read.
    """
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    return _account_records(accounts_path(base_dir)).get(account_id.strip())


def account_refuses(
    account_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> bool:
    """True when credentials of a member of this account must be refused:
    the account has a row and it is not active (or does not parse).  An id
    with no row refuses nothing (see account_record): this is for an account
    id someone else asserts (a gateway, an identity source).  For the
    account a local user's row names, use member_account, which refuses a
    missing row too."""
    record = account_record(account_id, base_dir=base_dir)
    return record is not None and not record.active


LEFTOVER_PASSWORD_REFUSE = "refuse"
LEFTOVER_PASSWORD_CLEAR = "clear"
LEFTOVER_PASSWORD_KEEP = "keep"
_LEFTOVER_PASSWORD_MODES = frozenset({LEFTOVER_PASSWORD_REFUSE, LEFTOVER_PASSWORD_CLEAR, LEFTOVER_PASSWORD_KEEP})


def member_account(
    user_id: str,
    account_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> AccountRecord | None:
    """The account a registered user's row names, failing closed.

    None when the row names no account: a single-user install, or a user
    created before accounts existed (an empty account_id, or a users.tsv
    with no account_id column), never looks at accounts.tsv.  Otherwise the
    account's AccountRecord, which may be inactive (the caller refuses that,
    see _refused_by_account).  Raises AccountUnusableError when the account
    has no row (or there is no accounts.tsv) or its row does not parse, and
    OSError when accounts.tsv cannot be read.

    Also raises AccountUnusableError (ACCOUNT_ROWS_CONFLICTING), whatever
    account_id says, when the user has several rows in users.tsv naming
    different accounts: their merged record names no account, and must not
    pass for a user with none (which would skip every account check).
    OSError when users.tsv cannot be read.
    """
    record = user_record(user_id, base_dir=base_dir)
    if record is not None and record.conflicting_accounts:
        raise AccountUnusableError(
            user_id,
            ",".join(account or "(none)" for account in record.conflicting_accounts),
            ACCOUNT_ROWS_CONFLICTING,
        )
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    record = account_record(account_id, base_dir=base_dir)
    if record is None:
        raise AccountUnusableError(user_id, account_id.strip(), ACCOUNT_ROW_MISSING)
    if not record.parsed:
        raise AccountUnusableError(user_id, account_id.strip(), ACCOUNT_ROW_UNPARSED)
    return record


def create_user(
    payload: Mapping[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    leftover_password: str = LEFTOVER_PASSWORD_REFUSE,
) -> dict[str, Any]:
    """Create a user and return its public payload.

    Credentials already stored under the new id -- a password, sessions
    still signed in, API keys: credentials.tsv, sessions.tsv and
    api_keys.tsv outlive a user removed by hand, and a create can stop
    between its writes -- would become the new user's: whoever holds such a
    token is signed in as the new user once its row exists.
    ``leftover_password`` says what to do about them: "refuse" (the
    default) raises LeftoverCredentialsError and creates nothing; "clear"
    removes the password, ends the sessions and deletes the keys, logs a
    warning and creates the user, for a caller whose user must start with
    no credentials anyway (if clearing fails, nothing is created); "keep"
    is only for a caller that wrote the password itself a moment ago for
    this very user (first-time setup, create-superuser): the password is
    kept, but leftover sessions and keys are cleared as for "clear", since
    that caller wrote neither."""
    if leftover_password not in _LEFTOVER_PASSWORD_MODES:
        raise ValueError(f"leftover_password must be one of: {', '.join(sorted(_LEFTOVER_PASSWORD_MODES))}")
    account_id = _optional_identity_id(payload.get("account_id"), "account_id")
    if account_id is not None:
        _find_account(account_id, base_dir=base_dir)

    created_at = _format_timestamp(now or _now())
    user = IdentityUser(
        user_id=_identity_id(payload.get("user_id"), "user_id", prefix="usr"),
        account_id=account_id,
        email=_optional_text(payload.get("email"), "email"),
        display_name=_optional_text(payload.get("display_name"), "display_name") or "",
        status=_status(payload.get("status")),
        roles=_string_tuple(payload.get("roles", ()), "roles"),
        subscriptions=_string_tuple(payload.get("subscriptions", ()), "subscriptions"),
        created_at=created_at,
        updated_at=created_at,
        identity_source=_optional_identity_id(payload.get("identity_source"), "identity_source"),
    )

    path = users_path(base_dir)
    with _file_lock(path):
        users = _read_users(path)
        if any(existing.user_id == user.user_id for existing in users):
            raise InvalidIdentityPayloadError(f"User already exists: {user.user_id}")
        _no_leftover_credentials(user.user_id, mode=leftover_password, base_dir=base_dir, now=now)
        users.append(user)
        _write_users(path, users)

    return user.public_payload()


def leftover_credentials(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """What is stored under a user id apart from its users.tsv row.

    {"password": bool, "sessions": int, "api_keys": int}: whether
    credentials.tsv has a row for it, how many of its sessions are still
    signed in (not ended, not expired), how many API keys it holds.  For an
    id with no user these are leftovers (see create_user).  Raises OSError
    when one of the files cannot be read: a store that cannot say is not
    a store with nothing in it.
    """
    import object_api_keys      # both import this module
    import object_credentials

    checked_at = now or _now()
    sessions = sum(
        1
        for session in _read_sessions(sessions_path(base_dir))
        if session.user_id == user_id and session.is_active(checked_at)
    )
    return {
        "password": object_credentials.has_password(user_id, base_dir=base_dir),
        "sessions": sessions,
        "api_keys": len(object_api_keys.list_api_keys(user_id, base_dir=base_dir)),
    }


def clear_leftover_credentials(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Remove what is stored under a user id that has no user: the operator's
    way forward when create_user refuses leftovers.

    Removes the password, ends every session and deletes every API key under
    the id; returns {"password": bool, "sessions": int, "api_keys": int},
    what was removed.  Raises InvalidIdentityPayloadError when the id has a
    user (its credentials are its own: use remove-password, sign-out or key
    revocation), and whatever the stores raise when they cannot be written.
    """
    normalized = _identity_id(user_id, "user_id")
    path = users_path(base_dir)
    with _file_lock(path):
        if user_record(normalized, base_dir=base_dir) is not None:
            raise InvalidIdentityPayloadError(
                f"User {normalized} exists; its credentials are not leftovers"
            )
        return _clear_leftovers(normalized, password=True, base_dir=base_dir, now=now)


def _clear_leftovers(user_id: str, *, password: bool, base_dir: Path | str, now: datetime | None) -> dict[str, Any]:
    import object_api_keys      # both import this module
    import object_credentials

    # Any failure here raises before the caller writes a user, since a new user would take over whatever
    # is left.  Sessions first, so the count is theirs (remove_password would end them too).
    sessions = revoke_user_sessions(user_id, base_dir=base_dir, now=now)
    api_keys = object_api_keys.revoke_user_api_keys(user_id, base_dir=base_dir)
    removed = password and object_credentials.remove_password(user_id, base_dir=base_dir, now=now)
    return {"password": bool(removed), "sessions": sessions, "api_keys": api_keys}


def _no_leftover_credentials(user_id: str, *, mode: str, base_dir: Path | str, now: datetime | None) -> None:
    """Refuse, or clear, credentials stored under an id that has no user yet (see create_user)."""
    found = leftover_credentials(user_id, base_dir=base_dir, now=now)
    keep_password = mode == LEFTOVER_PASSWORD_KEEP
    if keep_password:
        found["password"] = False   # the caller wrote it for this user a moment ago
    if not (found["password"] or found["sessions"] or found["api_keys"]):
        return
    if mode == LEFTOVER_PASSWORD_REFUSE:
        raise LeftoverCredentialsError(
            user_id, password=found["password"], sessions=found["sessions"], api_keys=found["api_keys"]
        )
    removed = _clear_leftovers(user_id, password=not keep_password, base_dir=base_dir, now=now)
    _LOG.warning(
        "Cleared credentials left under user id %s, which had no user, before creating that user: "
        "password removed: %s, sessions ended: %d, API keys deleted: %d",
        user_id, "yes" if removed["password"] else "no", removed["sessions"], removed["api_keys"],
    )


def list_users(
    *,
    account_id: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """Return all users, optionally scoped to one account."""
    normalized_account_id = _optional_identity_id(account_id, "account_id")
    users = _read_users(users_path(base_dir))
    if normalized_account_id is not None:
        users = [user for user in users if user.account_id == normalized_account_id]
    return [user.public_payload() for user in users]


def get_user(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Return one user payload."""
    return _find_user(user_id, base_dir=base_dir).public_payload()


def find_users_by_email(
    email: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """Return every user whose email matches, ignoring case (any status)."""
    wanted = (email or "").strip().casefold()
    if not wanted:
        return []
    return [
        user.public_payload()
        for user in _read_users(users_path(base_dir))
        if (user.email or "").strip().casefold() == wanted
    ]


def email_key(value: Any) -> str:
    """One address's identity: spaces trimmed, Unicode NFKC normalised and case folded.

    NFKC folds compatibility forms that look the same as plain letters
    (fullwidth letters such as U+FF41, the "fi" ligature U+FB01, an accented
    letter written precomposed or combining), and casefold folds case (German
    sharp s and "ss" too), so every way of writing one
    address maps to one key. Normalised again after folding, as casefold can
    undo NFKC. Mixed-script lookalikes (Cyrillic U+0430 for Latin "a") are
    different characters and keep different keys: telling those apart needs
    the confusables table, which the standard library does not have."""
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return unicodedata.normalize("NFKC", text.casefold()).strip()


def find_users_by_address(
    email: str,
    *,
    statuses: Iterable[str] | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """The users an address names, for sign-in, signup and reset, optionally only in these statuses.

    Users whose stored address matches ignoring case (find_users_by_email's
    rule) when there are any; otherwise those whose address has the same
    email_key. The case-only match comes first so that two users stored before
    lookalikes were folded together, under addresses that now share a key,
    each still sign in under their own spelling instead of both being
    refused as ambiguous."""
    wanted = (email or "").strip().casefold()
    key = email_key(email)
    if not wanted or not key:
        return []
    allowed = None if statuses is None else frozenset(statuses)
    users = [
        user for user in _read_users(users_path(base_dir))
        if allowed is None or user.status in allowed
    ]
    exact = [user for user in users if (user.email or "").strip().casefold() == wanted]
    found = exact or [user for user in users if user.email and email_key(user.email) == key]
    return [user.public_payload() for user in found]


def set_user_status(
    user_id: str,
    status: str,
    *,
    display_name: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Change one user's status (and, when given, display name) and return its public payload.

    Moving a user to any status but active also revokes every session and API
    key they hold (change_user_status says why).
    """
    return change_user_status(
        user_id, status, display_name=display_name, base_dir=base_dir, now=now
    )["user"]


def change_user_status(
    user_id: str,
    status: str,
    *,
    display_name: str | None = None,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Change one user's status; return the user and what was revoked.

    Leaving "active" revokes every session (marked revoked) and deletes every
    API key the user holds.  Refusing them at resolution time (user_standing)
    is what locks the user out, and it does so on its own -- also for a status
    edited into users.tsv by hand or by another process.  Revocation is for
    the day they are re-enabled: without it, re-enabling silently resurrects
    every credential they had, including a key on a laptop that left with
    them.  So re-enabling restores the person, not their old tokens; they sign
    in again and mint new keys.  Revocation runs after the status write, so
    there is no moment where the user is active with credentials half gone.
    """
    if not isinstance(status, str) or not status.strip():
        raise InvalidIdentityPayloadError("status is required")
    new_status = _status(status)
    found = _update_user(
        user_id,
        lambda user: replace(
            user,
            status=new_status,
            display_name=user.display_name if display_name is None else display_name,
        ),
        base_dir=base_dir,
        now=now,
    )
    sessions_revoked = api_keys_revoked = 0
    if new_status != ACTIVE_STATUS:
        sessions_revoked, api_keys_revoked = _revoke_user_credentials(
            found.user_id, base_dir=base_dir, now=now
        )
    return {
        "user": found.public_payload(),
        "sessions_revoked": sessions_revoked,
        "api_keys_revoked": api_keys_revoked,
    }


def set_user_roles(
    user_id: str,
    roles: Any,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Replace one user's roles; return the user and how many sessions were revoked.

    Sessions and API keys both pick a role change up on the next request
    (resolve_session_token and the key path read the user's row).  Every
    session of this user that was minted holding a role outside the new set
    is also revoked, as it was when sessions kept the roles they were minted
    with; sessions whose roles all survive are left alone, so granting a role
    signs nobody out and applies at once.
    """
    if not isinstance(roles, (list, tuple)):
        raise InvalidIdentityPayloadError("roles must be a list of strings")
    new_roles = _string_tuple(list(roles), "roles")
    found = _update_user(
        user_id, lambda user: replace(user, roles=new_roles), base_dir=base_dir, now=now
    )
    allowed = set(new_roles)
    revoked = _revoke_sessions_where(
        lambda session: session.user_id == found.user_id and not set(session.roles) <= allowed,
        base_dir=base_dir,
        now=now,
    )
    return {"user": found.public_payload(), "sessions_revoked": revoked}


def set_user_identity_source(
    user_id: str,
    source: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Link a local user to an identity source by name (None or "" unlinks).

    Linked, a remote identity from that source naming this user id is
    accepted as this user (still subject to the row's status and account);
    unlinked, it is refused. Nothing else about the user changes.
    """
    linked = _optional_identity_id(source, "identity_source")
    found = _update_user(
        user_id, lambda user: replace(user, identity_source=linked), base_dir=base_dir, now=now
    )
    return found.public_payload()


def offboard_user(
    user_id: str,
    *,
    clear_roles: bool = False,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Disable a user and revoke every session and API key, in one step.

    With clear_roles the user's roles are emptied in the same users.tsv write,
    so a later re-enable starts from no authority rather than from whatever
    the person held when they left.  Returns the user, the counts, and the
    roles that were cleared (for the audit line).  Idempotent: offboarding an
    already offboarded user revokes nothing and succeeds.

    Not touched, deliberately: the password credential (disabled already
    refuses password login, and re-enabling should not force a reset), the
    user's own provider service keys (their secrets, not credentials to this
    server), and roles granted through the permission policy's user_roles map
    (policy, not identity -- an operator edits it on purpose).
    """
    cleared: tuple[str, ...] = ()

    def disable(user: IdentityUser) -> IdentityUser:
        nonlocal cleared
        if clear_roles:
            cleared = user.roles
            return replace(user, status=DISABLED_STATUS, roles=())
        return replace(user, status=DISABLED_STATUS)

    found = _update_user(user_id, disable, base_dir=base_dir, now=now)
    sessions_revoked, api_keys_revoked = _revoke_user_credentials(
        found.user_id, base_dir=base_dir, now=now
    )
    return {
        "user": found.public_payload(),
        "sessions_revoked": sessions_revoked,
        "api_keys_revoked": api_keys_revoked,
        "roles_cleared": list(cleared),
    }


def user_standing(
    user_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> str:
    """Return STANDING_ACTIVE, STANDING_INACTIVE or STANDING_ABSENT for a user id.

    See the STANDING_* constants.  Cheap enough to call on every request: the
    parse is cached against users.tsv's stat signature.
    """
    record = user_record(user_id, base_dir=base_dir)
    if record is None:
        return STANDING_ABSENT
    return STANDING_ACTIVE if record.active else STANDING_INACTIVE


def user_record(
    user_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> UserRecord | None:
    """The user's current standing and roles from users.tsv, or None for no row.

    Stat-cached like user_standing (the same cache).  Raises OSError when
    users.tsv exists but cannot be read.
    """
    if not isinstance(user_id, str) or not user_id.strip():
        return None
    return _user_standings(users_path(base_dir)).get(user_id.strip())


def users_file_present(base_dir: Path | str = DEFAULT_DATA_DIR) -> bool:
    """False when users.tsv is not there at all (or its directory cannot be searched).

    A credential bound to a registered user (see ROLES_FROM_*) whose user has
    no row is dead -- unless there is no users file to have a row in: that is
    a store that cannot be read, not a deleted user, and must not revoke every
    session on the box.
    """
    try:
        os.stat(users_path(base_dir))
    except OSError:
        return False
    return True


def credential_owner_allowed(
    user_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    require_known_user: bool = False,
) -> bool:
    """True when a session or API key naming this user may authenticate."""
    standing = user_standing(user_id, base_dir=base_dir)
    if standing == STANDING_ACTIVE:
        return True
    return standing == STANDING_ABSENT and not require_known_user


def _update_user(
    user_id: str,
    change: Any,
    *,
    base_dir: Path | str,
    now: datetime | None,
) -> IdentityUser:
    """Apply `change` to one user row under the users lock and write it back."""
    normalized = _identity_id(user_id, "user_id")
    path = users_path(base_dir)
    updated_at = _format_timestamp(now or _now())
    with _file_lock(path):
        users = _read_users(path)
        found: IdentityUser | None = None
        for index, user in enumerate(users):
            if user.user_id == normalized:
                found = replace(change(user), updated_at=updated_at)
                users[index] = found
                break
        if found is None:
            raise UserNotFoundError(f"User not found: {normalized}")
        _write_users(path, users)
    return found


def _revoke_user_credentials(
    user_id: str,
    *,
    base_dir: Path | str,
    now: datetime | None,
) -> tuple[int, int]:
    # Imported here: object_api_keys imports this module for hash_token and
    # user_standing.
    import object_api_keys

    sessions_revoked = revoke_user_sessions(user_id, base_dir=base_dir, now=now)
    api_keys_revoked = object_api_keys.revoke_user_api_keys(user_id, base_dir=base_dir)
    return sessions_revoked, api_keys_revoked


def create_session(
    payload: Mapping[str, Any],
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    require_known_user: bool = False,
) -> dict[str, Any]:
    """Create a session and return its public payload plus the one-time token."""
    created_at = now or _now()
    token = object_secret_mentions.mint_bearer_token(lambda: secrets.token_urlsafe(32))
    user_id = _required_text(payload.get("user_id"), "user_id")
    user = _lookup_user(user_id, base_dir=base_dir)

    if user is None and require_known_user:
        raise UserNotFoundError(f"User not found: {user_id}")
    # The standing check also catches a row that exists but does not parse,
    # which _lookup_user reports as no user at all.
    if (user is not None and not user.is_active()) or user_standing(
        user_id, base_dir=base_dir
    ) == STANDING_INACTIVE:
        raise InvalidSessionPayloadError(f"User is not active: {user_id}")
    # A registered user's account must have a row that parses (fail closed,
    # AccountUnusableError) and be active, read as resolve_session_token
    # reads it on every request.
    member = member_account(user.user_id, user.account_id, base_dir=base_dir) if user is not None else None
    if member is not None and not member.active:
        raise InvalidSessionPayloadError(f"Account is not active: {user.account_id}")
    account = _session_account(payload, user, base_dir=base_dir)
    if account is not None and not account.is_active():
        raise InvalidSessionPayloadError(f"Account is not active: {account.account_id}")

    default_roles = user.roles if user is not None else ()
    if user is None:
        roles_from = ""
    elif "roles" in payload or "subscriptions" in payload:
        roles_from = ROLES_FROM_SESSION
    else:
        roles_from = ROLES_FROM_USER
    default_subscriptions = _merged_strings(
        user.subscriptions if user is not None else (),
        account.subscriptions if account is not None else (),
    )

    session = IdentitySession(
        session_id=_new_session_id(),
        token_hash=hash_token(token),
        user_id=user_id,
        account_id=_session_account_id(payload, user, account),
        roles=_string_tuple(payload.get("roles", default_roles), "roles"),
        subscriptions=_string_tuple(
            payload.get("subscriptions", default_subscriptions),
            "subscriptions",
        ),
        label=_optional_text(payload.get("label"), "label") or "",
        created_at=_format_timestamp(created_at),
        expires_at=_format_timestamp(
            created_at + timedelta(seconds=_ttl_seconds(payload.get("ttl_seconds")))
        ),
        roles_from=roles_from,
    )

    path = sessions_path(base_dir)
    with _file_lock(path):
        sessions = _read_sessions(path)
        sessions.append(session)
        _write_sessions(path, sessions)

    return {"session": session.public_payload(), "token": token}


def list_sessions(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> list[dict[str, Any]]:
    """Return all sessions without raw tokens or token hashes."""
    return [session.public_payload() for session in _read_sessions(sessions_path(base_dir))]


def get_session(
    session_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> dict[str, Any]:
    """Return one public session payload."""
    session = _find_session(session_id, base_dir=base_dir)
    return session.public_payload()


def revoke_session(
    session_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Mark one session revoked and return its public payload."""
    if not validate_session_id(session_id):
        raise InvalidSessionPayloadError(f"Invalid session id: {session_id}")

    path = sessions_path(base_dir)
    revoked_at = _format_timestamp(now or _now())
    with _file_lock(path):
        sessions = _read_sessions(path)
        updated: list[IdentitySession] = []
        found: IdentitySession | None = None
        for session in sessions:
            if session.session_id == session_id:
                found = replace(session, revoked_at=session.revoked_at or revoked_at)
                updated.append(found)
            else:
                updated.append(session)

        if found is None:
            raise SessionNotFoundError(f"Session not found: {session_id}")

        _write_sessions(path, updated)
        return found.public_payload()


def revoke_user_sessions(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    keep_session_id: str | None = None,
) -> int:
    """Revoke every unrevoked session of one user; return how many.

    keep_session_id spares that one session, and only if it is this user's:
    a user changing their own password stays signed in where they are.
    """
    return _revoke_sessions_where(
        lambda session: session.user_id == user_id
        and not (keep_session_id and session.session_id == keep_session_id),
        base_dir=base_dir,
        now=now,
    )


def _revoke_sessions_where(
    predicate: Any,
    *,
    base_dir: Path | str,
    now: datetime | None,
) -> int:
    path = sessions_path(base_dir)
    revoked_at = _format_timestamp(now or _now())
    count = 0
    with _file_lock(path):
        sessions = _read_sessions(path)
        updated: list[IdentitySession] = []
        for session in sessions:
            if not session.revoked_at and predicate(session):
                session = replace(session, revoked_at=revoked_at)
                count += 1
            updated.append(session)
        if count:
            _write_sessions(path, updated)
    return count


def resolve_session_token(
    token: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: datetime | None = None,
    require_known_user: bool = False,
    raise_account_unusable: bool = False,
) -> IdentitySession | None:
    """Return the active session matching a raw token, if any.

    A live session whose user is no longer active (user_standing) is no
    session: disabling a user must lock out the sessions they already hold,
    not only refuse new ones.  With require_known_user, a session naming a
    user with no row is refused too.

    The roles, account and subscriptions on the returned session are the
    user's current ones (see ROLES_FROM_*), read from users.tsv (and
    accounts.tsv for the account's subscriptions) through the same stat
    cache, so a role or subscription removed, or a move between accounts,
    applies on the next request.  A session whose user is
    disabled, or was registered and no longer has a row, is ended here as
    well as refused (marked revoked, like a sign-out), so re-enabling or
    re-creating the user does not bring it back.  A row that does not parse
    refuses the session without ending it: that may be a typo being fixed.
    The same holds for the user's account (or, for an ad hoc session with no
    user row, the account it was minted naming): while its row in
    accounts.tsv is not active the session is refused, and ended unless the
    row does not parse (set_account_status).  A registered user whose row
    names an account with no row at all, or whose account row does not
    parse, is refused too (member_account), and nothing is ended; with
    raise_account_unusable the caller gets AccountUnusableError instead of
    None, to tell the user and the operator why.  A user whose row names no
    account never reads accounts.tsv.  An ad hoc session (no user row)
    naming an account with no row is not refused: gateways name accounts
    this box need not know.

    Raises OSError when users.tsv or accounts.tsv cannot be read, or when
    users.tsv is missing and the session is bound to a registered user: the
    caller answers 503 under enforcement rather than guessing.
    """
    if not token:
        return None

    token_hash = hash_token(token)
    checked_at = now or _now()
    snapshot = _sessions_snapshot(sessions_path(base_dir))
    # First matching row wins; an inactive first match means no session.  The
    # dict only locates the row; the comparison stays constant-time.
    position = snapshot.first_position.get(token_hash)
    bad = snapshot.first_non_ascii
    if bad is not None and (position is None or position > bad):
        # The linear scan this replaces would have raised TypeError at this row.
        hmac.compare_digest(snapshot.sessions[bad].token_hash, token_hash)
    if position is None:
        return None
    session = snapshot.sessions[position]
    if not hmac.compare_digest(session.token_hash, token_hash):
        return None
    if not session.is_active(checked_at):
        return None
    record = user_record(session.user_id, base_dir=base_dir)
    if record is None:
        if session.roles_from:
            # Minted for a registered user who has no row now: deleted.
            if not users_file_present(base_dir):
                raise FileNotFoundError(f"Identity users file is missing: {users_path(base_dir)}")
            _end_session(session, base_dir=base_dir, now=now)
            return None
        if require_known_user:
            return None
        # An ad hoc session minted naming an account is that account's too.
        account = account_record(session.account_id, base_dir=base_dir)
        if _refused_by_account(session, account, base_dir=base_dir, now=now):
            return None
        return session
    if not record.active:
        if record.roles is not None:
            _end_session(session, base_dir=base_dir, now=now)
        return None
    try:
        account = member_account(session.user_id, record.account_id, base_dir=base_dir)
    except AccountUnusableError:
        if raise_account_unusable:
            raise
        return None
    if _refused_by_account(session, account, base_dir=base_dir, now=now):
        return None
    current = record.roles or ()
    if session.roles_from == ROLES_FROM_USER:
        roles = current
        account_id = record.account_id
        subscriptions = _current_subscriptions(record, account)
    else:
        roles = tuple(role for role in session.roles if role in current)
        account_id = session.account_id if session.account_id == record.account_id else None
        subscriptions = ()
        if session.subscriptions:
            held = _current_subscriptions(record, account)
            subscriptions = tuple(name for name in session.subscriptions if name in held)
    if (roles, account_id, subscriptions) != (session.roles, session.account_id, session.subscriptions):
        session = replace(session, roles=roles, account_id=account_id, subscriptions=subscriptions)
    return session


def _refused_by_account(
    session: IdentitySession,
    account: AccountRecord | None,
    *,
    base_dir: Path | str,
    now: datetime | None,
) -> bool:
    """True when the session's account is not active: refuse the session.

    A disabled account's sessions are ended as well, like a disabled user's,
    so a disable written by hand or by another process does not leave them
    to come back on re-enable (set_account_status ends them at once).  A row
    that does not parse refuses without ending, as for users.
    """
    if account is None or account.active:
        return False
    if account.parsed:
        _end_session(session, base_dir=base_dir, now=now)
    return True


def _current_subscriptions(record: UserRecord, account: AccountRecord | None) -> tuple[str, ...]:
    """The user's own subscriptions plus their account's (account_record of
    record.account_id), as create_session merges them, from the rows as they
    are now.  An account that is missing or not active contributes none."""
    own = record.subscriptions or ()
    if not record.account_id or account is None or not account.active:
        return own
    return _merged_strings(own, account.subscriptions)


def _end_session(
    session: IdentitySession,
    *,
    base_dir: Path | str,
    now: datetime | None,
) -> None:
    """Mark a session whose user is gone or disabled revoked, best effort.

    The refusal does not depend on this write: the user's row refuses the
    session on every request anyway.  It is what keeps the session from
    coming back if the user is re-enabled or re-created.
    """
    try:
        _revoke_sessions_where(
            lambda stored: stored.session_id == session.session_id
            and stored.token_hash == session.token_hash,
            base_dir=base_dir,
            now=now,
        )
    except OSError:
        pass


def hash_token(token: str) -> str:
    """Return the stored hash for a raw session token."""
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_session_id(session_id: str) -> bool:
    """Return True when a session id is route-safe."""
    if not isinstance(session_id, str):
        return False
    return object_ids.is_uuid4(session_id) or bool(_LEGACY_SESSION_ID_RE.fullmatch(session_id))


def _find_session(
    session_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> IdentitySession:
    if not validate_session_id(session_id):
        raise InvalidSessionPayloadError(f"Invalid session id: {session_id}")

    for session in _read_sessions(sessions_path(base_dir)):
        if session.session_id == session_id:
            return session

    raise SessionNotFoundError(f"Session not found: {session_id}")


def _find_account(
    account_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> IdentityAccount:
    normalized = _identity_id(account_id, "account_id")
    for account in _read_accounts(accounts_path(base_dir)):
        if account.account_id == normalized:
            return account
    raise AccountNotFoundError(f"Account not found: {normalized}")


def _find_user(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> IdentityUser:
    normalized = _identity_id(user_id, "user_id")
    for user in _read_users(users_path(base_dir)):
        if user.user_id == normalized:
            return user
    raise UserNotFoundError(f"User not found: {normalized}")


def _lookup_user(
    user_id: str,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> IdentityUser | None:
    try:
        return _find_user(user_id, base_dir=base_dir)
    except UserNotFoundError:
        return None


def _lookup_account(
    account_id: str | None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> IdentityAccount | None:
    if account_id is None:
        return None
    try:
        return _find_account(account_id, base_dir=base_dir)
    except AccountNotFoundError:
        return None


@dataclass(frozen=True)
class _SessionSnapshot:
    """Immutable parsed view of one sessions file (never handed to callers)."""

    sessions: tuple[IdentitySession, ...]
    first_position: dict[str, int]
    first_non_ascii: int | None


def _read_sessions(path: Path) -> list[IdentitySession]:
    """Return a fresh, caller-owned list of the stored sessions."""
    return list(_sessions_snapshot(path).sessions)


def _sessions_snapshot(path: Path) -> _SessionSnapshot:
    """Return the parsed sessions, re-parsing only when the file changed.

    Only parsed rows are cached, never the is-active answer, so expiry is
    still judged against the caller's clock on every lookup.  The stat is
    taken before the parse: a write that lands mid-parse leaves a key that no
    longer matches, so the next call re-parses.  Other processes write this
    file too, hence the stat check on every call.
    """
    global _SESSION_CACHE_GENERATION
    cache_key = str(path)
    try:
        info = os.stat(path)
    except OSError:
        # Missing or unreadable: defer to the parser's own behaviour.
        _drop_session_cache(cache_key)
        return _build_snapshot(_parse_sessions_file(path))
    signature = (info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns)
    with _SESSION_CACHE_LOCK:
        cached = _SESSION_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        generation = _SESSION_CACHE_GENERATION
    parsed_at = time.time_ns()
    snapshot = _build_snapshot(_parse_sessions_file(path))
    racy = parsed_at - max(info.st_mtime_ns, info.st_ctime_ns) < _SESSION_CACHE_RACY_NS
    with _SESSION_CACHE_LOCK:
        # A concurrent in-module write bumps the generation; do not store a
        # snapshot that may predate it.
        if generation == _SESSION_CACHE_GENERATION and not racy:
            if cache_key not in _SESSION_CACHE and len(_SESSION_CACHE) >= _SESSION_CACHE_MAX_PATHS:
                _SESSION_CACHE.clear()
            _SESSION_CACHE[cache_key] = (signature, snapshot)
        elif cache_key in _SESSION_CACHE:
            del _SESSION_CACHE[cache_key]
    return snapshot


def _drop_session_cache(cache_key: str) -> None:
    global _SESSION_CACHE_GENERATION
    with _SESSION_CACHE_LOCK:
        _SESSION_CACHE_GENERATION += 1
        _SESSION_CACHE.pop(cache_key, None)


def _build_snapshot(sessions: list[IdentitySession]) -> _SessionSnapshot:
    first_position: dict[str, int] = {}
    first_non_ascii: int | None = None
    for position, session in enumerate(sessions):
        first_position.setdefault(session.token_hash, position)
        if first_non_ascii is None and not session.token_hash.isascii():
            first_non_ascii = position
    return _SessionSnapshot(tuple(sessions), first_position, first_non_ascii)


def _parse_sessions_file(path: Path) -> list[IdentitySession]:
    if not path.exists():
        return []

    sessions: list[IdentitySession] = []
    with path.open(newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        for row in rows:
            if not row:
                continue
            try:
                sessions.append(_session_from_row(row))
            except (InvalidSessionPayloadError, ValueError):
                continue
    return sessions


def _read_accounts(path: Path) -> list[IdentityAccount]:
    if not path.exists():
        return []

    accounts: list[IdentityAccount] = []
    with path.open(newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        for row in rows:
            if not row:
                continue
            try:
                accounts.append(_account_from_row(row))
            except (InvalidIdentityPayloadError, ValueError):
                continue
    return accounts


def _read_users(path: Path) -> list[IdentityUser]:
    if not path.exists():
        return []

    users: list[IdentityUser] = []
    with path.open(newline="") as handle:
        rows = csv.DictReader(handle, delimiter="\t")
        for row in rows:
            if not row:
                continue
            try:
                users.append(_user_from_row(row))
            except (InvalidIdentityPayloadError, ValueError):
                continue
    return users


def _user_standings(path: Path) -> dict[str, UserRecord]:
    """user_id -> UserRecord for every row of users.tsv, cached by stat signature."""
    return _stat_cached(path, _parse_user_standings)


def _account_records(path: Path) -> dict[str, AccountRecord]:
    """account_id -> AccountRecord for every row of accounts.tsv, cached the same way."""
    return _stat_cached(path, _parse_account_records)


def _stat_cached(path: Path, parse: Any) -> dict[str, Any]:
    """parse(path), cached by the file's stat signature.

    The same scheme as _sessions_snapshot: stat before parse, re-parse when
    the signature moves, never cache a file young enough that a same-size
    in-place rewrite could share its signature, and drop on our own writes.
    """
    cache_key = str(path)
    try:
        info = os.stat(path)
    except OSError:
        _drop_standing_cache(cache_key)
        return parse(path)
    signature = (info.st_mtime_ns, info.st_size, info.st_ino, info.st_ctime_ns)
    with _STANDING_CACHE_LOCK:
        cached = _STANDING_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return cached[1]
        generation = _STANDING_CACHE_GENERATION
    parsed_at = time.time_ns()
    standings = parse(path)
    racy = parsed_at - max(info.st_mtime_ns, info.st_ctime_ns) < _SESSION_CACHE_RACY_NS
    with _STANDING_CACHE_LOCK:
        if generation == _STANDING_CACHE_GENERATION and not racy:
            if cache_key not in _STANDING_CACHE and len(_STANDING_CACHE) >= _SESSION_CACHE_MAX_PATHS:
                _STANDING_CACHE.clear()
            _STANDING_CACHE[cache_key] = (signature, standings)
        elif cache_key in _STANDING_CACHE:
            del _STANDING_CACHE[cache_key]
    return standings


def _drop_standing_cache(cache_key: str) -> None:
    global _STANDING_CACHE_GENERATION
    with _STANDING_CACHE_LOCK:
        _STANDING_CACHE_GENERATION += 1
        _STANDING_CACHE.pop(cache_key, None)


def _parse_user_standings(path: Path) -> dict[str, UserRecord]:
    """Read every row that names a user id, including rows _read_users skips.

    A row that fails to parse is inactive, not missing, and an id that appears
    twice is active only if every one of its rows is, holds only the roles and
    subscriptions every one of its rows gives it, and has an account only if
    every row names the same one.  When rows that parse name different
    accounts (or one names none), conflicting_accounts lists them, so that
    member_account refuses the user rather than read "no account".
    """
    if not path.exists():
        return {}
    standings: dict[str, UserRecord] = {}
    accounts_named: dict[str, set[str]] = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if not row:
                continue
            raw_id = row.get("user_id")
            user_id = raw_id.strip() if isinstance(raw_id, str) else ""
            if not user_id:
                continue
            try:
                user = _user_from_row(row)
                record = UserRecord(
                    user.is_active(), user.roles, user.account_id, user.subscriptions,
                    user.identity_source,
                )
                accounts_named.setdefault(user_id, set()).add(user.account_id or "")
            except (InvalidIdentityPayloadError, ValueError, TypeError, AttributeError):
                record = UserRecord(False, None)
            earlier = standings.get(user_id)
            if earlier is not None:
                record = UserRecord(
                    earlier.active and record.active,
                    _both(earlier.roles, record.roles),
                    earlier.account_id if earlier.account_id == record.account_id else None,
                    _both(earlier.subscriptions, record.subscriptions),
                    earlier.identity_source
                    if earlier.identity_source == record.identity_source
                    else None,
                )
            standings[user_id] = record
    for user_id, named in accounts_named.items():
        if len(named) > 1:
            standings[user_id] = standings[user_id]._replace(conflicting_accounts=tuple(sorted(named)))
    return standings


def _both(first: tuple[str, ...] | None, second: tuple[str, ...] | None) -> tuple[str, ...] | None:
    """The names two rows for one id both give (None if either did not parse)."""
    if first is None or second is None:
        return None
    return tuple(name for name in first if name in second)


def _parse_account_records(path: Path) -> dict[str, AccountRecord]:
    """Every row of accounts.tsv that names an account id.

    A row that fails to parse is an inactive account with no subscriptions,
    and an id that appears twice is active only if every one of its rows is,
    with only the subscriptions every one of its rows gives it.
    """
    if not path.exists():
        return {}
    records: dict[str, AccountRecord] = {}
    with path.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if not row:
                continue
            raw_id = row.get("account_id")
            account_id = raw_id.strip() if isinstance(raw_id, str) else ""
            if not account_id:
                continue
            try:
                account = _account_from_row(row)
                record = AccountRecord(account.is_active(), account.subscriptions)
            except (InvalidIdentityPayloadError, ValueError, TypeError, AttributeError):
                record = AccountRecord(False, (), parsed=False)
            earlier = records.get(account_id)
            if earlier is not None:
                record = AccountRecord(
                    earlier.active and record.active,
                    _both(earlier.subscriptions, record.subscriptions) or (),
                    earlier.parsed and record.parsed,
                )
            records[account_id] = record
    return records


def _write_sessions(path: Path, sessions: Iterable[IdentitySession]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    with temp_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SESSION_FIELDS, delimiter="\t")
        writer.writeheader()
        for session in sessions:
            writer.writerow(_session_to_row(session))
    try:
        temp_path.replace(path)
    finally:
        # Drop even on failure: never leave a parse of a file we just touched.
        _drop_session_cache(str(path))


def _write_accounts(path: Path, accounts: Iterable[IdentityAccount]) -> None:
    _write_account_rows(path, ACCOUNT_FIELDS, (_account_to_row(account) for account in accounts))


def _write_account_rows(
    path: Path, fieldnames: Iterable[str], rows: Iterable[Mapping[str, Any]]
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    with temp_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fieldnames), delimiter="\t")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    try:
        temp_path.replace(path)
    finally:
        _drop_standing_cache(str(path))


def _write_users(path: Path, users: Iterable[IdentityUser]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.tmp")
    with temp_path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=USER_FIELDS, delimiter="\t")
        writer.writeheader()
        for user in users:
            writer.writerow(_user_to_row(user))
    try:
        temp_path.replace(path)
    finally:
        _drop_standing_cache(str(path))


def _account_from_row(row: Mapping[str, str]) -> IdentityAccount:
    account_id = _identity_id(row.get("account_id"), "account_id")
    created_at = _required_text(row.get("created_at"), "created_at")
    updated_at = _required_text(row.get("updated_at"), "updated_at")
    _parse_timestamp(created_at)
    _parse_timestamp(updated_at)
    return IdentityAccount(
        account_id=account_id,
        name=str(row.get("name", "")),
        status=_status(row.get("status")),
        subscriptions=_json_string_tuple(row.get("subscriptions", "[]"), "subscriptions"),
        created_at=created_at,
        updated_at=updated_at,
    )


def _user_from_row(row: Mapping[str, str]) -> IdentityUser:
    user_id = _identity_id(row.get("user_id"), "user_id")
    created_at = _required_text(row.get("created_at"), "created_at")
    updated_at = _required_text(row.get("updated_at"), "updated_at")
    _parse_timestamp(created_at)
    _parse_timestamp(updated_at)
    return IdentityUser(
        user_id=user_id,
        account_id=_optional_identity_id(row.get("account_id"), "account_id"),
        email=_empty_to_none(row.get("email")),
        display_name=str(row.get("display_name", "")),
        status=_stored_status(row.get("status")),
        roles=_json_string_tuple(row.get("roles", "[]"), "roles"),
        subscriptions=_json_string_tuple(row.get("subscriptions", "[]"), "subscriptions"),
        created_at=created_at,
        updated_at=updated_at,
        identity_source=_optional_identity_id(row.get("identity_source"), "identity_source"),
    )


def _session_from_row(row: Mapping[str, str]) -> IdentitySession:
    session_id = str(row.get("session_id", ""))
    if not validate_session_id(session_id):
        raise InvalidSessionPayloadError(f"Invalid session id: {session_id}")

    token_hash = _stored_token_hash(row.get("token_hash"))
    created_at = _required_text(row.get("created_at"), "created_at")
    expires_at = _required_text(row.get("expires_at"), "expires_at")
    _parse_timestamp(created_at)
    _parse_timestamp(expires_at)

    return IdentitySession(
        session_id=session_id,
        token_hash=token_hash,
        user_id=_required_text(row.get("user_id"), "user_id"),
        account_id=_empty_to_none(row.get("account_id")),
        roles=_json_string_tuple(row.get("roles", "[]"), "roles"),
        subscriptions=_json_string_tuple(row.get("subscriptions", "[]"), "subscriptions"),
        label=str(row.get("label", "")),
        created_at=created_at,
        expires_at=expires_at,
        revoked_at=_empty_to_none(row.get("revoked_at")),
        roles_from=_stored_roles_from(row.get("roles_from")),
    )


def _stored_roles_from(value: str | None) -> str:
    """A roles_from this code does not know is the strictest binding: capped
    by the user's roles, and ended with the user's row."""
    text = (value or "").strip()
    return text if text in _ROLES_FROM_VALUES else ROLES_FROM_SESSION


def _account_to_row(account: IdentityAccount) -> dict[str, str]:
    return {
        "account_id": account.account_id,
        "name": account.name,
        "status": account.status,
        "subscriptions": json.dumps(list(account.subscriptions), separators=(",", ":")),
        "created_at": account.created_at,
        "updated_at": account.updated_at,
    }


def _user_to_row(user: IdentityUser) -> dict[str, str]:
    return {
        "user_id": user.user_id,
        "account_id": user.account_id or "",
        "email": user.email or "",
        "display_name": user.display_name,
        "status": user.status,
        "roles": json.dumps(list(user.roles), separators=(",", ":")),
        "subscriptions": json.dumps(list(user.subscriptions), separators=(",", ":")),
        "created_at": user.created_at,
        "updated_at": user.updated_at,
        "identity_source": user.identity_source or "",
    }


def _session_to_row(session: IdentitySession) -> dict[str, str]:
    return {
        "session_id": session.session_id,
        "token_hash": session.token_hash,
        "user_id": session.user_id,
        "account_id": session.account_id or "",
        "roles": json.dumps(list(session.roles), separators=(",", ":")),
        "subscriptions": json.dumps(list(session.subscriptions), separators=(",", ":")),
        "label": session.label,
        "created_at": session.created_at,
        "expires_at": session.expires_at,
        "revoked_at": session.revoked_at or "",
        "roles_from": session.roles_from,
    }


def _new_session_id() -> str:
    return object_ids.new_uuid4()


def _identity_path(filename: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    root = Path(base_dir) / IDENTITY_DIR
    path = root / filename
    resolved_root = root.resolve(strict=False)
    resolved_path = path.resolve(strict=False)

    try:
        resolved_path.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError("Identity path escapes identity directory") from exc

    return path


def _identity_id(value: Any, field: str, *, prefix: str | None = None) -> str:
    if value is None and prefix is not None:
        value = object_ids.new_uuid4()
    text = _required_text(value, field)
    if not _IDENTITY_ID_RE.fullmatch(text):
        raise InvalidIdentityPayloadError(f"{field} contains unsafe identifier")
    return text


def _optional_identity_id(value: Any, field: str) -> str | None:
    text = _optional_text(value, field)
    if text is None:
        return None
    if not _IDENTITY_ID_RE.fullmatch(text):
        raise InvalidIdentityPayloadError(f"{field} contains unsafe identifier")
    return text


def _status(value: Any) -> str:
    status = _optional_text(value, "status") or ACTIVE_STATUS
    if status not in ALLOWED_STATUSES:
        raise InvalidIdentityPayloadError(f"status must be one of: {', '.join(sorted(ALLOWED_STATUSES))}")
    return status


def _stored_status(value: Any) -> str:
    """A user status as stored, kept verbatim even when this code does not know it.

    Writes still go through _status, so only known statuses are ever written
    here.  On read, a status nobody recognises (a hand edit, a newer version's
    "suspended") used to make the row fail to parse and vanish -- and a user
    who vanishes reads as "no such user", which ad hoc sessions treat as
    allowed.  Kept verbatim instead, it lists, shows up in GET /identity/users,
    can be corrected through the status route, and is_active() says no.  An
    empty status is not quietly "active" either.
    """
    text = value.strip() if isinstance(value, str) else ""
    if len(text) > 64 or any(ord(char) < 32 for char in text):
        return "invalid"
    return text


def _session_account(
    payload: Mapping[str, Any],
    user: IdentityUser | None,
    *,
    base_dir: Path | str,
) -> IdentityAccount | None:
    payload_account_id = _optional_identity_id(payload.get("account_id"), "account_id")
    if user is not None and payload_account_id and user.account_id != payload_account_id:
        raise InvalidSessionPayloadError("account_id does not match registered user")

    account_id = payload_account_id or (user.account_id if user is not None else None)
    if account_id is None:
        return None

    account = _lookup_account(account_id, base_dir=base_dir)
    if account is None and user is not None:
        raise AccountNotFoundError(f"Account not found: {account_id}")
    return account


def _session_account_id(
    payload: Mapping[str, Any],
    user: IdentityUser | None,
    account: IdentityAccount | None,
) -> str | None:
    payload_account_id = _optional_identity_id(payload.get("account_id"), "account_id")
    if payload_account_id is not None:
        return payload_account_id
    if account is not None:
        return account.account_id
    return user.account_id if user is not None else None


def _merged_strings(*groups: Iterable[str]) -> tuple[str, ...]:
    merged: list[str] = []
    seen = set()
    for group in groups:
        for item in group:
            if item not in seen:
                merged.append(item)
                seen.add(item)
    return tuple(merged)


def _ttl_seconds(value: Any) -> int:
    if value is None:
        return DEFAULT_SESSION_TTL_SECONDS
    if isinstance(value, bool):
        raise InvalidSessionPayloadError("ttl_seconds must be an integer")
    try:
        ttl = int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidSessionPayloadError("ttl_seconds must be an integer") from exc

    if ttl <= 0:
        raise InvalidSessionPayloadError("ttl_seconds must be greater than zero")
    return min(ttl, MAX_SESSION_TTL_SECONDS)


def _required_text(value: Any, field: str) -> str:
    text = _optional_text(value, field)
    if text is None:
        raise InvalidSessionPayloadError(f"{field} is required")
    return text


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidSessionPayloadError(f"{field} must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > 256 or any(ord(char) < 32 for char in text):
        raise InvalidSessionPayloadError(f"{field} contains unsafe text")
    return text


def _string_tuple(value: Any, field: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        raise InvalidSessionPayloadError(f"{field} must be a list of strings")

    output: list[str] = []
    seen = set()
    for item in values:
        text = _required_text(item, field)
        if text not in seen:
            output.append(text)
            seen.add(text)
    return tuple(output)


def _json_string_tuple(value: str, field: str) -> tuple[str, ...]:
    try:
        payload = json.loads(value or "[]")
    except json.JSONDecodeError as exc:
        raise InvalidSessionPayloadError(f"{field} is invalid JSON") from exc
    return _string_tuple(payload, field)


def _stored_token_hash(value: str | None) -> str:
    text = (value or "").strip()
    if not text.startswith("sha256:") or len(text) != len("sha256:") + 64:
        raise InvalidSessionPayloadError("token_hash is invalid")
    return text


def _empty_to_none(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _file_lock(path: Path) -> threading.Lock:
    resolved = path.resolve(strict=False)
    with _FILE_LOCKS_LOCK:
        lock = _FILE_LOCKS.get(resolved)
        if lock is None:
            lock = threading.Lock()
            _FILE_LOCKS[resolved] = lock
        return lock
