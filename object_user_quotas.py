"""Per-user storage quotas for user-namespace (u_<id>_*) objects.

The sandbox simulation (2026-12-01) stored 30 MiB of state and created 60
objects as one customer with no error; disk and inode exhaustion were one bad
customer away. Three limits, each env-tunable, each ``0`` for "unlimited":

``DBBASIC_USER_MAX_OBJECTS`` (default 100)
    Objects one user may own. A small shop's real count is a few dozen; 100
    leaves headroom while capping the number of files and directories a user
    can create.
``DBBASIC_USER_MAX_STATE_BYTES`` (default 5 MiB)
    Size of ONE object's state file (all keys together). State is rewritten in
    full on every write, so a large state file is also a slow one; 5 MiB is far
    beyond what a small app keeps there. Worst case per user is therefore
    objects x 5 MiB, which the object cap bounds.
``DBBASIC_USER_MAX_FILES_BYTES`` (default 100 MiB)
    Total bytes of ``_files.put`` storage across ALL of a user's objects,
    the same figure as the long-standing per-user upload quota
    (``DBBASIC_USER_FILES_QUOTA_BYTES``).

Only user objects are limited; system and package objects are the operator's.
Pure checks: callers pass the sizes, nothing here writes.
"""

from __future__ import annotations

import os
from pathlib import Path

from object_namespace import parse_user_object_id

MAX_OBJECTS_ENV = "DBBASIC_USER_MAX_OBJECTS"
MAX_STATE_BYTES_ENV = "DBBASIC_USER_MAX_STATE_BYTES"
MAX_FILES_BYTES_ENV = "DBBASIC_USER_MAX_FILES_BYTES"

DEFAULT_MAX_OBJECTS = 100
DEFAULT_MAX_STATE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_FILES_BYTES = 100 * 1024 * 1024


class UserQuotaExceededError(ValueError):
    """A user-namespace quota would be exceeded; the message names the limit."""

    def __init__(self, message: str, *, limit_env: str, limit: int) -> None:
        super().__init__(message)
        self.limit_env = limit_env
        self.limit = limit


def _limit(env: str, default: int) -> int:
    raw = os.environ.get(env, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def max_objects() -> int:
    return _limit(MAX_OBJECTS_ENV, DEFAULT_MAX_OBJECTS)


def max_state_bytes() -> int:
    return _limit(MAX_STATE_BYTES_ENV, DEFAULT_MAX_STATE_BYTES)


def max_files_bytes() -> int:
    return _limit(MAX_FILES_BYTES_ENV, DEFAULT_MAX_FILES_BYTES)


def check_state_size(object_id: str, size_bytes: int, previous_bytes: int = 0) -> None:
    """Refuse a state file of ``size_bytes`` for a user object.

    A write that does not grow the file is always allowed, so a user already
    over a newly lowered limit can still delete keys to get back under it."""
    if parse_user_object_id(object_id) is None:
        return
    limit = max_state_bytes()
    if limit and size_bytes > limit and size_bytes > previous_bytes:
        raise UserQuotaExceededError(
            f"State quota exceeded for {object_id}: {size_bytes} bytes > {limit} bytes "
            f"({MAX_STATE_BYTES_ENV}). Delete keys you no longer need.",
            limit_env=MAX_STATE_BYTES_ENV,
            limit=limit,
        )


def check_object_count(user_id: int | str, existing_count: int) -> None:
    """Refuse creating one more object when the user already has ``existing_count``."""
    limit = max_objects()
    if limit and existing_count >= limit:
        raise UserQuotaExceededError(
            f"Object quota exceeded for user {user_id}: already {existing_count} objects, "
            f"the limit is {limit} ({MAX_OBJECTS_ENV}). Destroy one you no longer use.",
            limit_env=MAX_OBJECTS_ENV,
            limit=limit,
        )


def user_files_usage_bytes(user_id: int | str, base_dir: Path | str) -> int:
    """Total ``_files`` bytes across the user's objects."""
    files_root = Path(base_dir) / "files"
    prefix = f"u_{int(user_id)}_"
    total = 0
    if not files_root.is_dir():
        return 0
    for directory in files_root.iterdir():
        if not directory.name.startswith(prefix) or not directory.is_dir():
            continue
        for path in directory.rglob("*"):
            try:
                if path.is_file() and not path.is_symlink():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


def check_files_write(
    object_id: str,
    base_dir: Path | str,
    *,
    new_size: int,
    replaced_size: int,
) -> None:
    """Refuse a ``_files`` write that would take the user past the files quota."""
    parsed = parse_user_object_id(object_id)
    if parsed is None:
        return
    limit = max_files_bytes()
    if not limit:
        return
    used = user_files_usage_bytes(parsed[0], base_dir)
    projected = used - replaced_size + new_size
    if projected > limit and new_size > replaced_size:
        raise UserQuotaExceededError(
            f"File quota exceeded for user {parsed[0]}: {projected} bytes > {limit} bytes "
            f"({MAX_FILES_BYTES_ENV}); {used} bytes already stored. Delete files you no longer need.",
            limit_env=MAX_FILES_BYTES_ENV,
            limit=limit,
        )
