"""Object state storage.

The working prototype stores object state in plain TSV files:

data/state/{object_id}/state.tsv

Rows are either ``key<TAB>value`` or ``key<TAB>value<TAB>timestamp``. The
timestamp column is ignored by read-only callers; it exists for replication and
conflict handling in the full runtime.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

try:  # POSIX only; elsewhere the in-process lock still serialises threads
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None

import object_user_quotas
from object_namespace import validate_object_id
from object_versions import DEFAULT_DATA_DIR, InvalidObjectIdError

STATE_FILE = "state.tsv"

# Writers of one state file take a per-file thread lock plus an flock on
# ``state.tsv.lock`` (the cross-process half: pool workers, spawned children,
# the daemon). The lock is re-entrant per thread so update()'s ``after_set``
# callback may call back into the manager.
_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.RLock] = {}
_LOCK_DEPTH = threading.local()


@contextmanager
def _state_lock(state_file: Path):
    key = str(state_file)
    with _LOCKS_GUARD:
        thread_lock = _THREAD_LOCKS.setdefault(key, threading.RLock())
    depths = getattr(_LOCK_DEPTH, "depths", None)
    if depths is None:
        depths = _LOCK_DEPTH.depths = {}
    with thread_lock:
        depth = depths.get(key, 0)
        lock_file = None
        if depth == 0 and fcntl is not None:
            state_file.parent.mkdir(parents=True, exist_ok=True)
            lock_file = open(state_file.with_name(state_file.name + ".lock"), "a")
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        depths[key] = depth + 1
        try:
            yield
        finally:
            depths[key] = depth
            if lock_file is not None:
                try:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()


class ObjectStateManager:
    """Runtime-owned object state manager."""

    def __init__(self, object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR, *, load: bool = True):
        self.object_id = object_id
        self.base_dir = Path(base_dir)
        self.state_file = object_state_file(object_id, base_dir)
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        # load=False is for a writer that goes straight to update(), which
        # reads the file itself under the lock: parsing here too would be wasted.
        self._state = get_object_state(object_id, base_dir) if load else {}

    def get(self, key: str, default: Any = None) -> Any:
        """Return one state value."""
        return self._state.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set one state value and persist the object state file."""
        _validate_state_key(key)
        with _state_lock(self.state_file):
            self._state = get_object_state(self.object_id, self.base_dir)
            self._state[key] = value
            _write_object_state(self.state_file, self._state, timestamp=time.time())

    def increment(self, key: str, delta: int | float = 1) -> int | float:
        """Atomically add ``delta`` to a numeric value and return the new value.

        A missing key starts at 0. The read-modify-write happens under the
        state file's lock, reloading from disk first, so concurrent threads
        and processes never lose an update. A non-numeric existing value
        raises TypeError and is left untouched.
        """
        _validate_state_key(key)
        if isinstance(delta, bool) or not isinstance(delta, (int, float)):
            raise TypeError("increment delta must be a number")
        with _state_lock(self.state_file):
            self._state = get_object_state(self.object_id, self.base_dir)
            current = self._state.get(key, 0)
            if isinstance(current, bool) or not isinstance(current, (int, float)):
                raise TypeError(f"State value for {key!r} is not numeric")
            new_value = current + delta
            self._state[key] = new_value
            _write_object_state(self.state_file, self._state, timestamp=time.time())
        return new_value

    def delete(self, key: str) -> None:
        """Delete one state value and persist the object state file."""
        _validate_state_key(key)
        with _state_lock(self.state_file):
            self._state = get_object_state(self.object_id, self.base_dir)
            if key in self._state:
                del self._state[key]
                _write_object_state(self.state_file, self._state, timestamp=time.time())

    def delete_many(self, keys: Iterable[str]) -> int:
        """Delete state values in one atomic rewrite and return the removed count."""
        clean_keys = list(dict.fromkeys(keys))
        for key in clean_keys:
            _validate_state_key(key)

        with _state_lock(self.state_file):
            self._state = get_object_state(self.object_id, self.base_dir)
            removed = 0
            for key in clean_keys:
                if key in self._state:
                    del self._state[key]
                    removed += 1

            if removed:
                _write_object_state(self.state_file, self._state, timestamp=time.time())

        return removed

    def update(
        self,
        set_items: Mapping[str, Any],
        *,
        after_set: Callable[[dict[str, Any]], Iterable[str]] | None = None,
    ) -> int:
        """Set several keys, then optionally delete others, in ONE rewrite.

        set()/delete_many() each re-read the whole file and rewrite it, so
        "set this, then delete whatever the result says to drop" costs two
        full parses and two full rewrites of a file that may be a thousand
        rows long. This re-reads the file once under the state lock, applies
        both steps and writes once, so a concurrent set()/increment()/update()
        is never lost and the file is never visible half-done. Build the
        manager with load=False when update() is the only call, to parse once.

        `after_set(state)` is called with the state AFTER `set_items` were
        applied and returns the keys to delete; it must not mutate `state`.
        Returns how many keys were deleted.
        """
        clean = {}
        for key, value in set_items.items():
            _validate_state_key(key)
            clean[key] = value
        with _state_lock(self.state_file):
            self._state = get_object_state(self.object_id, self.base_dir)
            self._state.update(clean)

            removed = 0
            if after_set is not None:
                for key in dict.fromkeys(after_set(self._state)):
                    _validate_state_key(key)
                    if key in self._state:
                        del self._state[key]
                        removed += 1

            _write_object_state(self.state_file, self._state, timestamp=time.time())
        return removed

    def modify(self, change: Callable[[dict[str, Any]], Any]) -> Any:
        """Read, decide and write under ONE hold of the state lock.

        For a writer whose decision depends on other keys -- "add this row
        unless the owner already has ten", "write the run bookkeeping back
        unless the row was deleted meanwhile" -- set()/update() cannot help:
        the read they would decide from is not inside their lock. `change`
        gets a fresh copy of the state, mutates it in place and returns
        anything; the file is rewritten only when the copy differs.
        """
        with _state_lock(self.state_file):
            current = get_object_state(self.object_id, self.base_dir)
            working = dict(current)
            result = change(working)
            if working != current:
                for key in working:
                    _validate_state_key(key)
                _write_object_state(self.state_file, working, timestamp=time.time())
            self._state = working
        return result

    def get_all(self) -> dict[str, Any]:
        """Return all loaded state values."""
        return dict(self._state)

    def reload(self) -> None:
        """Reload state from disk."""
        self._state = get_object_state(self.object_id, self.base_dir)


def get_object_state(object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR) -> dict[str, Any]:
    """Return object state from ``data/state/{object_id}/state.tsv``."""
    state_file = object_state_file(object_id, base_dir)
    if not state_file.exists() or not state_file.is_file():
        return {}

    state: dict[str, Any] = {}
    with state_file.open("r") as f:
        for line in f:
            row = _parse_state_row(line)
            if row is None:
                continue
            key, value = row
            state[key] = _coerce_value(value)

    return state


def object_state_file(object_id: str, base_dir: Path | str = DEFAULT_DATA_DIR) -> Path:
    """Return a validated object state file path."""
    if not validate_object_id(object_id):
        raise InvalidObjectIdError(f"Invalid object ID: {object_id}")

    state_root = Path(base_dir) / "state"
    state_dir = state_root / object_id
    resolved_root = state_root.resolve(strict=False)
    resolved_dir = state_dir.resolve(strict=False)

    try:
        resolved_dir.relative_to(resolved_root)
    except ValueError as exc:
        raise InvalidObjectIdError(f"Object ID escapes state directory: {object_id}") from exc

    return state_dir / STATE_FILE


def _parse_state_row(line: str) -> tuple[str, str] | None:
    stripped = line.strip()
    if not stripped:
        return None

    parts = stripped.split("\t")
    if parts[0] == "key" or len(parts) < 2:
        return None

    return parts[0], parts[1]


def _write_object_state(state_file: Path, state: dict[str, Any], timestamp: float) -> None:
    state_file.parent.mkdir(parents=True, exist_ok=True)
    temp_path = state_file.with_name(f".{state_file.name}.tmp")

    text = "".join(f"{key}\t{value}\t{timestamp}\n" for key, value in sorted(state.items()))
    # The one place every state write ends up (helpers, the sandbox proxy,
    # the daemon): a user object's file may not outgrow its quota.
    previous = state_file.stat().st_size if state_file.exists() else 0
    object_user_quotas.check_state_size(
        state_file.parent.name, len(text.encode("utf-8")), previous
    )
    with temp_path.open("w") as f:
        f.write(text)

    temp_path.replace(state_file)


def _validate_state_key(key: str) -> None:
    if not isinstance(key, str) or not key:
        raise ValueError("State key must be a non-empty string")
    if any(char in key for char in "\t\r\n"):
        raise ValueError(f"Invalid state key: {key!r}")


def _coerce_value(value: str) -> Any:
    # A JSON object, array or string can never parse as a number. Most state
    # values in a busy system are exactly that (the events log is one JSON
    # object per row), and for them the two attempts below were two raised
    # and caught exceptions per row, on every read of the whole file.
    if value[:1] in ("{", "[", '"'):
        return value
    try:
        return int(value)
    except ValueError:
        try:
            return float(value)
        except ValueError:
            return value
