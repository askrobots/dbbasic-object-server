"""``_schedule`` / ``_unschedule``: an object keeps itself fresh.

The askrobots object server injected ``_schedule(interval_seconds,
method_name)`` and ``_unschedule(method_name=None)`` into every object, and
objects ported from it still call them: a weather or RSS cache that
refreshes itself every half hour, a scan processor that drains its inbox
every 30 seconds. There, the schedule lived in a dict inside one server
process and was lost on every restart. Here it is a row on the daemon's
own task board -- the ``task_*`` keys of the ``scheduler`` trigger object
that ``object_daemon.process_scheduler`` already reads -- so it survives
restarts, shows up in ``GET /daemon/scheduler/tasks`` and the scheduler
board, and runs only where the daemon runs.

A self-scheduled row looks like any other task plus two markers::

    {"id": "obj.<object_id>.<method>", "kind": "object_method",
     "object_id": ..., "method": "refresh", "type": "interval",
     "schedule": "1800", "interval_seconds": 1800, "next_run": ..., ...}

- One row per (object_id, method): the id is derived from the pair, so
  scheduling again is an upsert. An unchanged interval leaves the row (and
  its next_run) untouched -- ported objects call ``_schedule`` on every
  GET behind a module-level ``_scheduler_registered`` flag that is never
  set in a fresh process (spawn mode, the sandbox), and resetting next_run
  on each call would mean the method never ran on a busy object.
- ``kind: object_method`` tells the daemon that ``method`` is a function
  name in the object (``tick``, ``refresh``), not an HTTP verb: it is run
  by exactly that name, called with no arguments when its signature allows
  (the askrobots calling convention), and never upper-cased.
- Limits: an interval below ``DBBASIC_SCHEDULE_MIN_INTERVAL_SECONDS``
  (default 5) is refused for system objects and below
  ``DBBASIC_SCHEDULE_USER_MIN_INTERVAL_SECONDS`` (default 60) for user
  objects (``u_<uid>_*``), and one user's objects may hold at most
  ``DBBASIC_SCHEDULE_USER_MAX_TASKS`` (default 10) self-scheduled rows.
  The board is therefore bounded: at most one row per object method, and
  per user a fixed count. Refusals raise ``ScheduleError`` (a ValueError)
  in the calling object -- never a silent no-op.

User objects reach this only through the sandbox's helper proxy, which
binds the call to the calling object's own id (``object_sandbox``); the
daemon then runs the method on the normal path, so a user object runs
sandboxed with no identity of anyone's, and a system object runs as it
always does. Destroying an object (``DELETE /objects/{id}?destroy=true``)
removes its self-scheduled rows; package-declared schedules are left to
their package.
"""
from __future__ import annotations

import json
import math
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import object_state
from object_sandbox import HTTP_VERB_NAMES, SCHEDULED_METHOD_RE, ScheduleError
from object_versions import DEFAULT_DATA_DIR

SCHEDULER_OBJECT_ID = "scheduler"
SCHEDULER_PREFIX = "task_"
TASK_KIND = "object_method"
TASK_TYPE = "interval"

MIN_INTERVAL_ENV = "DBBASIC_SCHEDULE_MIN_INTERVAL_SECONDS"
USER_MIN_INTERVAL_ENV = "DBBASIC_SCHEDULE_USER_MIN_INTERVAL_SECONDS"
USER_MAX_TASKS_ENV = "DBBASIC_SCHEDULE_USER_MAX_TASKS"
DEFAULT_MIN_INTERVAL_SECONDS = 5
DEFAULT_USER_MIN_INTERVAL_SECONDS = 60
DEFAULT_USER_MAX_TASKS = 10


def _env_int(name: str, default: int, minimum: int) -> int:
    try:
        value = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default
    return max(value, minimum)


def min_interval_seconds(*, user: bool) -> int:
    if user:
        return _env_int(USER_MIN_INTERVAL_ENV, DEFAULT_USER_MIN_INTERVAL_SECONDS, 1)
    return _env_int(MIN_INTERVAL_ENV, DEFAULT_MIN_INTERVAL_SECONDS, 1)


def user_max_tasks() -> int:
    return _env_int(USER_MAX_TASKS_ENV, DEFAULT_USER_MAX_TASKS, 0)


def task_id(object_id: str, method: str) -> str:
    return f"obj.{object_id}.{method}"


def task_key(object_id: str, method: str) -> str:
    return f"{SCHEDULER_PREFIX}{task_id(object_id, method)}"


def _user_uid(object_id: str) -> str | None:
    import object_runtime_helpers

    return object_runtime_helpers._user_namespace(object_id)


def _clean_method(method_name: Any) -> str:
    if not isinstance(method_name, str) or not SCHEDULED_METHOD_RE.fullmatch(method_name):
        raise ScheduleError(
            f"method_name must name a public function of the object (letters, digits, "
            f"underscores, not starting with '_'), got {method_name!r}"
        )
    if method_name in HTTP_VERB_NAMES:
        raise ScheduleError(
            f"{method_name!r} is an HTTP method name, not a function to schedule; "
            "give the scheduled function its own name (for example 'refresh')"
        )
    return method_name


def _clean_interval(interval_seconds: Any, *, user: bool) -> int:
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)):
        raise ScheduleError("interval_seconds must be a number of seconds")
    if not math.isfinite(interval_seconds):
        raise ScheduleError("interval_seconds must be finite")
    interval = int(math.ceil(interval_seconds))
    floor = min_interval_seconds(user=user)
    if interval < floor:
        who = "a user object" if user else "an object"
        raise ScheduleError(f"interval_seconds must be at least {floor} for {who}, got {interval_seconds!r}")
    return interval


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat().replace("+00:00", "Z")


def _rows(state: dict[str, Any]):
    for key, value in state.items():
        if not key.startswith(SCHEDULER_PREFIX):
            continue
        try:
            row = json.loads(value) if isinstance(value, str) else None
        except (TypeError, ValueError):
            continue
        if isinstance(row, dict):
            yield key, row


def _manager(base_dir: Path | str) -> object_state.ObjectStateManager:
    return object_state.ObjectStateManager(SCHEDULER_OBJECT_ID, base_dir=base_dir, load=False)


def schedule(
    object_id: str,
    method_name: Any,
    interval_seconds: Any,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    now: int | None = None,
) -> dict[str, Any]:
    """Create or update the one interval task for (object_id, method_name)."""
    method = _clean_method(method_name)
    uid = _user_uid(object_id)
    interval = _clean_interval(interval_seconds, user=uid is not None)
    current = int(time.time() if now is None else now)
    key = task_key(object_id, method)
    actor = f"object:{object_id}"

    def change(state: dict[str, Any]) -> dict[str, Any]:
        existing = None
        if key in state:
            existing = next((row for k, row in _rows({key: state[key]})), None)
        if existing is not None:
            row = dict(existing)
            unchanged = (row.get("interval_seconds") == interval and row.get("status") == "active"
                         and row.get("type") == TASK_TYPE and row.get("kind") == TASK_KIND)
            if unchanged:
                return row
            row.update({
                "type": TASK_TYPE, "kind": TASK_KIND, "schedule": str(interval),
                "interval_seconds": interval, "status": "active",
                "next_run": current + interval, "updated_at": current,
                "updated_at_iso": _iso(current), "updated_by": actor,
            })
            row.pop("error", None)
        else:
            if uid is not None:
                owned = sum(
                    1 for _k, r in _rows(state)
                    if r.get("kind") == TASK_KIND and _user_uid(str(r.get("object_id") or "")) == uid
                )
                cap = user_max_tasks()
                if owned >= cap:
                    raise ScheduleError(
                        f"user {uid} already has {owned} scheduled method(s); the limit is {cap} "
                        f"({USER_MAX_TASKS_ENV}). Unschedule one first."
                    )
            row = {
                "id": task_id(object_id, method), "kind": TASK_KIND,
                "object_id": object_id, "method": method, "payload": {},
                "type": TASK_TYPE, "schedule": str(interval), "interval_seconds": interval,
                "status": "active", "next_run": current + interval, "last_run": None,
                "run_count": 0, "created_at": current, "created_at_iso": _iso(current),
                "created_by": actor, "updated_at": current, "updated_at_iso": _iso(current),
                "updated_by": actor,
            }
        state[key] = json.dumps(row, sort_keys=True, separators=(",", ":"))
        return row

    return _manager(base_dir).modify(change)


def unschedule(
    object_id: str,
    method_name: Any = None,
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
) -> int:
    """Remove this object's self-scheduled task for one method, or all of
    them (method_name None). Returns how many rows went; 0 is not an error,
    matching the old runtime."""
    method = None if method_name is None else _clean_method(method_name)

    def change(state: dict[str, Any]) -> int:
        doomed = [
            key for key, row in _rows(state)
            if row.get("kind") == TASK_KIND and row.get("object_id") == object_id
            and (method is None or row.get("method") == method)
        ]
        for key in doomed:
            del state[key]
        return len(doomed)

    return _manager(base_dir).modify(change)


def list_object_tasks(object_id: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> list[dict[str, Any]]:
    """What an object has scheduled for itself, for its owner to read.

    Only the fields an owner needs: which method, how often, when it next
    and last ran, how many times, and the last error if the daemon recorded
    one. No ids of other objects, no actor names.
    """
    manager = _manager(base_dir)
    manager.reload()
    out: list[dict[str, Any]] = []
    for _key, row in _rows(manager.get_all()):
        if row.get("kind") != TASK_KIND or row.get("object_id") != object_id:
            continue
        item = {
            "method": row.get("method"),
            "status": row.get("status"),
            "interval_seconds": row.get("interval_seconds"),
            "next_run": row.get("next_run"),
            "last_run": row.get("last_run"),
            "run_count": row.get("run_count", 0),
        }
        last_error = row.get("last_error") or row.get("error")
        if last_error:
            item["last_error"] = str(last_error)[:500]
        out.append(item)
    out.sort(key=lambda item: str(item["method"]))
    return out


def remove_object_tasks(object_id: str, *, base_dir: Path | str = DEFAULT_DATA_DIR) -> int:
    """Everything an object scheduled for itself, gone with the object."""
    return unschedule(object_id, None, base_dir=base_dir)


def helpers(object_id: str, module: Any, base_dir: Path | str) -> tuple[Callable, Callable]:
    """The ``_schedule``/``_unschedule`` pair injected into a system object.

    A method name the module does not define is refused at schedule time:
    the module is right here, so the check is free.
    """

    def _schedule(interval_seconds, method_name):
        if isinstance(method_name, str) and not callable(getattr(module, method_name, None)):
            raise ScheduleError(f"object {object_id} has no function {method_name!r} to schedule")
        return schedule(object_id, method_name, interval_seconds, base_dir=base_dir)

    def _unschedule(method_name=None):
        return unschedule(object_id, method_name, base_dir=base_dir)

    return _schedule, _unschedule


def restart_after_promotion(base_dir: Path | str = DEFAULT_DATA_DIR, *, now: int) -> dict[str, int]:
    """A promoted box's scheduler starts from now (object_replication.promote).

    Its task board is its own (object state is not replicated), and its
    daemon ran no pass while it followed, so any overdue ``next_run`` would
    fire at once on the first pass: a catch-up the old primary already ran.
    Every active row is moved on instead, never run: an interval row to now
    plus its interval; any other recurring row (cron) to "compute again",
    which the daemon does from now; a one-time row whose moment has passed
    is paused (``status: paused``, ``paused_reason``) for a person to look
    at, since it may already have run on the old primary. Returns the
    counts. A board that does not exist yet is left alone."""
    counts = {"moved": 0, "recomputed": 0, "paused": 0}

    def change(state: dict[str, Any]) -> None:
        for key, row in list(_rows(state)):
            if row.get("status") != "active":
                continue
            kind = row.get("type")
            if kind == "onetime":
                due = row.get("next_run")
                if isinstance(due, (int, float)) and due > now:
                    continue
                row.update(status="paused", paused_reason=(
                    "this box was promoted to primary after the task's time had passed; it may "
                    "have run on the old primary"))
                counts["paused"] += 1
            elif kind == TASK_TYPE and isinstance(row.get("interval_seconds"), int):
                row["next_run"] = now + int(row["interval_seconds"])
                counts["moved"] += 1
            else:
                row["next_run"] = None
                counts["recomputed"] += 1
            state[key] = json.dumps(row, sort_keys=True, separators=(",", ":"))

    if not object_state.object_state_file(SCHEDULER_OBJECT_ID, base_dir).exists():
        return counts
    _manager(base_dir).modify(change)
    return counts
