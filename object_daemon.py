#!/usr/bin/env python3
"""
Object Primitive Daemon — Scheduler, Queue, Events

Background worker that polls trigger objects and executes target objects.

Runs alongside the HTTP server, sharing file-based state (TSV).
Does not require HTTP or auth — executes objects directly via ObjectRuntime.

Usage:
    python object_daemon.py
    python object_daemon.py --interval 5   # poll every 5 seconds
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dbbasic_object_core.runtime.object_runtime import ObjectRuntime

try:
    from croniter import croniter
except ImportError:
    croniter = None

import object_analytics
import object_backup_index
import object_backup_schedule
import object_books_status
import object_change_dispatch
import object_collections
import object_connectors
import object_daemon_status
import object_email
import object_events
import object_identity
import object_logs
import object_ids
import object_materialize
import object_notify
import object_packages
import object_record_changes
import object_data_dir_fs
import object_records
import object_replication_journal
import object_rollups
import object_schedule
from object_execution import ObjectExecutionFailure, ObjectExecutionRequest, execute_object
from object_namespace import find_trigger_file, get_object_roots, resolve_object_id

# Daemon state
_running = True
EVENT_KEEP_COUNT_ENV = "DBBASIC_EVENT_KEEP_COUNT"
EVENT_KEEP_SECONDS_ENV = "DBBASIC_EVENT_KEEP_SECONDS"
EVENT_CLEANUP_INTERVAL_SECONDS = 60.0

# Compaction pass (docs/append-only-storage-design.md Compaction: "run on
# a schedule or when the superseded-row ratio passes a threshold -- never
# inline in a request"). See process_compactions.
COMPACTION_INTERVAL_SECONDS_ENV = "DBBASIC_COMPACTION_INTERVAL_SECONDS"
COMPACTION_BLOAT_RATIO_ENV = "DBBASIC_COMPACTION_BLOAT_RATIO"
_DEFAULT_COMPACTION_INTERVAL_SECONDS = 3600
_DEFAULT_COMPACTION_BLOAT_RATIO = 1.0
COMPACTION_MARKER_NAME = ".compaction_last_run"

# Stale-state auto-transition pass. The predecessor system's "48-hour
# auto-approve" job (waiting_on_client -> approved on tasks) was written
# but never scheduled anywhere, silently stranding 200+ records in a
# waiting state forever. To make that class of mistake impossible here,
# this pass ships ON by default -- see _DEFAULT_AUTO_TRANSITION_RULES --
# and requires no setup beyond running the daemon. See
# process_stale_transitions.
AUTO_TRANSITION_RULES_ENV = "DBBASIC_AUTO_TRANSITION_RULES"
AUTO_TRANSITION_INTERVAL_SECONDS_ENV = "DBBASIC_AUTO_TRANSITION_INTERVAL_SECONDS"
_DEFAULT_AUTO_TRANSITION_INTERVAL_SECONDS = 3600
AUTO_TRANSITION_MARKER_NAME = ".auto_transition_last_run"
AUTO_TRANSITION_ACTOR = "daemon:auto-transition"
_DEFAULT_AUTO_TRANSITION_RULES = json.dumps([
    {"collection": "tasks", "field": "status", "from": "waiting_on_client",
     "to": "approved", "after_hours": 48},
])

# Collections named in a rule but not found on disk (the owning package
# isn't installed) are logged once per process, not once per poll --
# see _apply_auto_transition_rule.
_WARNED_UNKNOWN_AUTO_TRANSITION_COLLECTIONS: set[str] = set()

# Materialize pass (plan/vocabulary/61-materialize-spec.md, object_materialize.py).
# Unlike process_rollups (whose due-gate lives entirely on each
# rollup_definitions row -- see process_rollups' own docstring),
# materialize's Events section explicitly asks for process_stale_
# transitions' marker-file-gated shape instead: "riding the exact
# marker-file-gated, try/except-per-item pattern process_stale_
# transitions already establishes." See process_materializations.
MATERIALIZE_INTERVAL_SECONDS_ENV = "DBBASIC_MATERIALIZE_INTERVAL_SECONDS"
_DEFAULT_MATERIALIZE_INTERVAL_SECONDS = 3600
MATERIALIZE_MARKER_NAME = ".materialize_last_run"
# 12 notify: the cursor file holds the ISO timestamp of the last record-change
# entry process_notifications has already turned into notifications. Unlike the
# other passes' interval markers, this is a POSITION (content), not a clock
# (mtime) -- the pass runs every poll for near-instant delivery and advances
# the cursor past what it processed. First run stamps it at "now" so a fresh
# install never backfills notifications for the entire change history.
NOTIFY_CURSOR_NAME = ".notify_cursor"

# Definitions referencing a source/output/child collection that doesn't
# exist yet (the owning package isn't installed) are logged once per
# process, not once per poll -- mirrors _WARNED_UNKNOWN_AUTO_TRANSITION_
# COLLECTIONS exactly (61's Degradation section names this precedent).
_WARNED_UNKNOWN_MATERIALIZE_COLLECTIONS: set[str] = set()


def log(msg, level='INFO'):
    ts = time.strftime('%Y-%m-%d %H:%M:%S')
    print(f"[{ts}] [{level}] {msg}")


_last_beat = 0.0


def _beat(base_dir, *, now=None):
    """Touch the data dir's daemon heartbeat (object_daemon_status.
    DAEMON_HEARTBEAT_NAME), at most once per DAEMON_HEARTBEAT_EVERY seconds.
    It is what lets /daemon/status and the server's startup line say "no
    daemon is running" instead of a box with scheduled passes simply looking
    quiet. One small file, overwritten in place: bounded by construction."""
    global _last_beat
    current = time.time() if now is None else now
    if current - _last_beat < object_daemon_status.DAEMON_HEARTBEAT_EVERY:
        return
    _last_beat = current
    try:
        path = Path(base_dir) / object_daemon_status.DAEMON_HEARTBEAT_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": os.getpid(), "at": int(current)}) + "\n")
    except OSError as exc:
        log(f"Heartbeat not written: {exc}", 'WARN')


# Task ids already reported as unschedulable in this process, so the ERROR
# line appears once per task per daemon start rather than once per poll.
_REPORTED_UNSCHEDULABLE: set[str] = set()


def _unschedulable_reason(task) -> str | None:
    """Why a task can never get a next run, or None when it can.

    A cron task with croniter missing, or with an expression croniter
    rejects, used to be skipped with no trace at all (the only hint was one
    boot line about croniter), so a stock install ran none of its 15
    package schedules and nothing anywhere said so."""
    task_type = task.get('type', '')
    if task_type == 'cron':
        if not croniter:
            return ("croniter is not installed, so this cron schedule can never "
                    "run; install the 'scheduler' extra: pip install -e '.[scheduler]'")
        return f"cron expression {task.get('schedule', '')!r} is not valid"
    if task_type == 'onetime':
        return f"onetime schedule {task.get('schedule', '')!r} is not an ISO timestamp"
    if task_type == 'interval':
        return f"interval schedule {task.get('schedule', '')!r} is not a positive number of seconds"
    return f"unknown schedule type {task_type!r} (expected cron, onetime or interval)"


def _report_unschedulable(obj, key, task):
    """Record on the task itself (visible in GET /daemon/scheduler/tasks and
    counted by /daemon/status) and log once per process -- never a silent
    skip."""
    reason = _unschedulable_reason(task)
    if task.get('error') != reason:
        task['error'] = reason
        obj.state_manager.set(key, json.dumps(task))
    task_id = str(task.get('id') or key)
    if task_id not in _REPORTED_UNSCHEDULABLE:
        _REPORTED_UNSCHEDULABLE.add(task_id)
        log(f"Scheduler: task {task_id} ({task.get('object_id')}) cannot be "
            f"scheduled: {reason}", 'ERROR')


def _object_roots() -> list[Path]:
    """Return object source roots in lookup order."""
    return get_object_roots()


def _find_trigger_file(trigger_name: str) -> Path | None:
    """Find a trigger object in the configured object roots."""
    return find_trigger_file(trigger_name)


# --- Scheduler ---

def process_scheduler(runtime: ObjectRuntime):
    """Check scheduler for due tasks and execute them."""
    scheduler_file = _find_trigger_file('scheduler')
    if scheduler_file is None:
        return

    obj = runtime.load_object(scheduler_file)  # ID = 'scheduler' (filename stem)
    obj.state_manager.reload()  # Re-read from disk (server may have written new tasks)
    state = obj.state_manager.get_all()
    now = int(time.time())

    for key, value in list(state.items()):
        if not key.startswith('task_'):
            continue

        try:
            task = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue

        if task.get('status') != 'active':
            continue

        # Calculate next_run if not set
        next_run = task.get('next_run')
        if next_run is None:
            next_run = _calculate_next_run(task)
            if next_run is None:
                _report_unschedulable(obj, key, task)
                continue
            task['next_run'] = next_run
            task.pop('error', None)
            obj.state_manager.set(key, json.dumps(task))

        if next_run > now:
            continue

        # Task is due — execute target
        target_id = task.get('object_id')
        method = task.get('method', 'POST')
        payload = task.get('payload', {})

        if not target_id:
            continue

        if task.get('kind') == object_schedule.TASK_KIND:
            _run_scheduled_method(runtime, obj, key, task, now)
            continue

        log(f"Scheduler: executing {target_id}.{method} (task {task['id']})")

        run_started = time.time()
        run_result = None
        run_error: Exception | None = None
        try:
            run_result = _execute_target(runtime, target_id, method, payload)
            log(f"Scheduler: {target_id}.{method} completed")
        except Exception as e:
            run_error = e
            log(f"Scheduler: {target_id}.{method} failed: {e}", 'ERROR')
            _log_task_failure(target_id, method, task.get('id'), e)
        _record_scheduler_run(
            task, target_id, method,
            started=run_started,
            duration_ms=int((time.time() - run_started) * 1000),
            result=run_result,
            error=run_error,
        )

        # Update task
        task['last_run'] = now
        task['run_count'] = task.get('run_count', 0) + 1
        _stamp_outcome(task, now, run_error)

        if task.get('type') == 'onetime':
            task['status'] = 'completed'
            task['next_run'] = None
        else:
            task['next_run'] = _calculate_next_run(task, after=now)

        obj.state_manager.set(key, json.dumps(task))


# Self-scheduled tasks (object_schedule) whose object or method is gone,
# already logged in this process: one WARN per task per daemon start, not
# one per interval.
_REPORTED_GONE: set[str] = set()


LAST_ERROR_MAX = 500


def _stamp_outcome(row, now, failure):
    """Record a run's outcome on the task row itself.

    A scheduled method that raised, timed out or was killed used to be
    indistinguishable from a healthy one: run_count went up, nothing else
    changed. Now the row says so -- last_error, last_error_at and
    consecutive_failures (reset by the next success; last_error is kept so
    "it failed once on Tuesday" is still readable).
    """
    if failure:
        row['last_error'] = str(failure)[:LAST_ERROR_MAX]
        row['last_error_at'] = now
        row['consecutive_failures'] = int(row.get('consecutive_failures') or 0) + 1
    elif row.get('consecutive_failures'):
        row['consecutive_failures'] = 0


def _log_task_failure(target_id, method, task_id, failure, base_dir=None):
    """One line in the TARGET object's own log, where its owner looks."""
    try:
        object_logs.append_object_log(
            str(target_id), 'ERROR',
            f"Scheduled {method} failed (task {task_id}): {failure}",
            base_dir or os.environ.get('DBBASIC_DATA_DIR', 'data'),
            scheduled_task=str(task_id), scheduled_method=str(method),
        )
    except Exception:  # noqa: BLE001 - a log line must never break the pass
        pass


def _run_scheduled_method(runtime, obj, key, task, now):
    """Run one method an object scheduled for itself (``_schedule``).

    It goes through execute_object like every other target, so a user
    object runs in its sandbox and a system object as usual. The payload
    carries no identity: the method runs as itself, never as whoever
    scheduled it and never as the admin. An object or method that has gone
    is skipped and logged, and the row keeps its interval (a reinstall
    brings it back); destroying the object through the API removes it.
    """
    target_id = str(task.get('object_id'))
    method = str(task.get('method') or '')
    task_id = str(task.get('id') or key)
    error_text = None
    run_result = None
    run_error: Exception | None = None
    run_started = time.time()

    if _find_object_file(target_id) is None:
        error_text = f"object {target_id} no longer exists; skipped"
    else:
        log(f"Scheduler: executing {target_id}.{method} (task {task_id})")
        request = ObjectExecutionRequest(
            object_id=target_id, method=method, payload={}, named_method=True)
        result = execute_object(runtime, request)
        if result.ok:
            run_result = result.result
            log(f"Scheduler: {target_id}.{method} completed")
            _REPORTED_GONE.discard(task_id)
        elif result.error is not None and result.error.type in (
                'MethodNotSupportedError', 'ObjectNotFoundError'):
            error_text = f"{target_id} has no method {method!r} any more; skipped"
        else:
            run_error = ObjectExecutionFailure(result)
            log(f"Scheduler: {target_id}.{method} failed: {run_error}", 'ERROR')
            _log_task_failure(target_id, method, task_id, run_error)

    if error_text is not None:
        if task_id not in _REPORTED_GONE:
            _REPORTED_GONE.add(task_id)
            log(f"Scheduler: task {task_id}: {error_text}", 'WARN')
            _log_task_failure(target_id, method, task_id, error_text)
    else:
        _record_scheduler_run(
            task, target_id, method,
            started=run_started,
            duration_ms=int((time.time() - run_started) * 1000),
            result=run_result,
            error=run_error,
        )

    def write_back(state):
        # Re-read under the lock: the method may have unscheduled itself
        # (the row must stay gone) or changed its interval (keep the new one).
        current = state.get(key)
        try:
            row = json.loads(current) if isinstance(current, str) else None
        except ValueError:
            row = None
        if not isinstance(row, dict):
            return
        if error_text is None:
            row['last_run'] = now
            row['run_count'] = row.get('run_count', 0) + 1
            row.pop('error', None)
            _stamp_outcome(row, now, run_error)
        else:
            row['error'] = error_text
            _stamp_outcome(row, now, error_text)
        if row.get('next_run') == task.get('next_run'):  # not rescheduled meanwhile
            row['next_run'] = _calculate_next_run(row, after=now)
        state[key] = json.dumps(row)

    modify = getattr(obj.state_manager, 'modify', None)
    if callable(modify):
        modify(write_back)
    else:  # a legacy runtime's manager: best effort, as before
        state = {key: json.dumps(task)}
        write_back(state)
        obj.state_manager.set(key, state[key])


def _record_scheduler_run(task, target_id, method, *, started, duration_ms,
                          result, error):
    """Append one scheduler_runs row -- run history an operator can query.

    A run's outcome must be a RECORD, not a stdout line only ssh can reach
    (the observability hole that let q9's auto-approve and this server's own
    scheduler passes sit dead unnoticed). Best-effort: skips silently when
    the scheduler_runs collection is not installed (system-dashboard ships
    it) and never breaks the pass.
    """
    try:
        base_dir = os.environ.get("DBBASIC_DATA_DIR", "data")
        row = {
            "id": object_ids.new_uuid4(),
            "task_id": str(task.get("id") or ""),
            "object_id": str(target_id),
            "method": str(method),
            "ok": "false" if error is not None else "true",
            "started_at": datetime.fromtimestamp(started, tz=timezone.utc).isoformat(),
            "duration_ms": str(int(duration_ms)),
            "result": "" if error is not None or result is None else json.dumps(result)[:2000],
            "error": str(error)[:2000] if error is not None else "",
            "error_type": type(error).__name__ if error is not None else "",
        }
        object_records.create_collection_record(
            "scheduler_runs", row, base_dir=base_dir, actor="daemon:scheduler"
        )
    except Exception:
        pass  # observability must never break the scheduling pass


def _calculate_next_run(task, after=None):
    """Calculate next run time for a task."""
    schedule = task.get('schedule', '')
    task_type = task.get('type', '')

    if after is None:
        after = int(time.time())

    if task_type == 'cron' and croniter:
        try:
            cron = croniter(schedule, after)
            return int(cron.get_next(float))
        except (ValueError, KeyError):
            return None

    elif task_type == 'onetime':
        try:
            dt = datetime.fromisoformat(schedule.replace('Z', '+00:00'))
            return int(dt.timestamp())
        except (ValueError, TypeError):
            return None

    elif task_type == 'interval':
        # object_schedule (_schedule): every N seconds, counted from the
        # last run -- a daemon that was down does not owe a backlog.
        try:
            seconds = int(str(schedule).strip())
        except (ValueError, TypeError):
            return None
        return after + seconds if seconds > 0 else None

    return None


# --- Queue ---

def process_queue(runtime: ObjectRuntime, max_messages=10):
    """Dequeue messages and execute target objects."""
    queue_file = _find_trigger_file('queue')
    if queue_file is None:
        return

    obj = runtime.load_object(queue_file)  # ID = 'queue' (filename stem)
    obj.state_manager.reload()  # Re-read from disk
    state = obj.state_manager.get_all()
    now = int(time.time())

    # Find pending, visible messages
    messages = []
    for key, value in state.items():
        if not key.startswith('msg_'):
            continue

        try:
            msg = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue

        if msg.get('status') != 'pending':
            continue

        # Check expiration. `or`-style defaulting rather than .get(key,
        # default): object_daemon_control.enqueue_message always WRITES
        # expires_at, using None to mean "never expires", so the key exists
        # and .get's default never applied -- every message enqueued through
        # the official API raised TypeError here and took the whole pass
        # down with it. The queue was fully built and unusable for exactly
        # that reason.
        expires_at = msg.get('expires_at')
        if expires_at is not None and expires_at < now:
            msg['status'] = 'expired'
            obj.state_manager.set(key, json.dumps(msg))
            continue

        # Check visibility (same defaulting hazard: visible_after is always
        # written, and a null there means "runnable now").
        visible_after = msg.get('visible_after')
        if visible_after is not None and visible_after > now:
            continue

        messages.append((key, msg))

    # Sort by priority (highest first), then timestamp (oldest first)
    messages.sort(key=lambda m: (-m[1].get('priority_level', 2), m[1].get('created_at', 0)))

    # Process up to max_messages
    for key, msg in messages[:max_messages]:
        body = msg.get('message', {})
        if not isinstance(body, dict):
            continue

        target_id = body.get('object_id')
        if not target_id:
            continue

        method = body.get('method', 'POST')
        payload = body.get('payload', {})

        log(f"Queue: executing {target_id}.{method} (msg {msg['id']}, queue {msg.get('queue_name')})")

        # Mark as processing
        msg['status'] = 'processing'
        msg['dequeued_at'] = now
        obj.state_manager.set(key, json.dumps(msg))

        try:
            _execute_target(runtime, target_id, method, payload)
            msg['status'] = 'completed'
            msg['completed_at'] = int(time.time())
            log(f"Queue: {target_id}.{method} completed")
        except Exception as e:
            log(f"Queue: {target_id}.{method} failed: {e}", 'ERROR')
            msg['attempts'] = msg.get('attempts', 0) + 1
            if msg['attempts'] >= msg.get('max_attempts', 3):
                msg['status'] = 'failed'
                msg['failed_at'] = int(time.time())
            else:
                msg['status'] = 'pending'
                msg['visible_after'] = int(time.time()) + (2 ** msg['attempts'])

        obj.state_manager.set(key, json.dumps(msg))


# --- Events ---

def process_events(runtime: ObjectRuntime):
    """Deliver events to subscribers via callback URLs."""
    events_file = _find_trigger_file('events')
    if events_file is None:
        return

    obj = runtime.load_object(events_file)  # ID = 'events' (filename stem)
    obj.state_manager.reload()  # Re-read from disk
    state = obj.state_manager.get_all()

    # Collect subscriptions and events
    subscriptions = {}
    events = {}

    for key, value in state.items():
        try:
            data = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue

        if key.startswith('sub_'):
            callback = data.get('callback_url')
            if callback:
                subscriptions[key] = data
        elif key.startswith('event_'):
            events[key] = data

    if not subscriptions or not events:
        return

    # Sort events by timestamp
    sorted_events = sorted(events.values(), key=lambda e: e.get('timestamp', 0))

    for sub_key, sub in subscriptions.items():
        event_type = sub.get('event_type')
        last_event_id = sub.get('last_event_id')
        callback_url = sub.get('callback_url')

        # Find events for this subscription
        matching = [e for e in sorted_events if e.get('event_type') == event_type]

        # Skip events already delivered
        if last_event_id:
            found = False
            pending = []
            for e in matching:
                if found:
                    pending.append(e)
                elif e.get('id') == last_event_id:
                    found = True
            if not found:
                # last_event_id not found, deliver all
                pending = matching
        else:
            pending = matching

        if not pending:
            continue

        # Deliver events
        for event in pending:
            status_code = None
            try:
                req = urllib.request.Request(
                    callback_url,
                    data=json.dumps(event).encode('utf-8'),
                    headers={'Content-Type': 'application/json'},
                    method='POST',
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    if hasattr(resp, 'getcode'):
                        status_code = resp.getcode()
                    else:
                        status_code = getattr(resp, 'status', None)
                log(f"Events: delivered {event['event_type']} ({event['id']}) to {sub['id']}")
                sub = object_events.record_subscription_delivery(
                    sub,
                    event,
                    success=True,
                    status_code=status_code,
                )
                obj.state_manager.set(sub_key, json.dumps(sub))
            except (urllib.error.URLError, OSError) as e:
                status_code = getattr(e, 'code', None)
                log(f"Events: failed to deliver to {callback_url}: {e}", 'WARN')
                sub = object_events.record_subscription_delivery(
                    sub,
                    event,
                    success=False,
                    status_code=status_code,
                    error=str(e),
                )
                obj.state_manager.set(sub_key, json.dumps(sub))
                break


# --- Rate Limit Cleanup ---

def cleanup_ratelimit(max_age=120, *, base_dir: Path | str = "data"):
    """Delete rate limit files older than max_age seconds."""
    ratelimit_dir = Path(base_dir) / 'ratelimit'
    if not ratelimit_dir.exists():
        return

    now = time.time()
    cutoff = now - max_age
    cleaned = 0

    for f in ratelimit_dir.iterdir():
        if not f.is_file() or not f.name.endswith('.txt'):
            continue
        try:
            # Check if file has any recent timestamps
            has_recent = False
            for line in f.read_text().strip().split('\n'):
                if line:
                    ts = float(line)
                    if ts > cutoff:
                        has_recent = True
                        break
            if not has_recent:
                f.unlink()
                cleaned += 1
        except (ValueError, IOError, OSError):
            # Corrupt or unreadable — safe to remove
            try:
                f.unlink()
                cleaned += 1
            except OSError:
                pass

    if cleaned:
        log(f"Cleanup: removed {cleaned} expired rate limit file(s)")


def cleanup_events(
    *,
    base_dir: Path | str = "data",
    keep_count: int | None = None,
    keep_seconds: int | None = None,
):
    """Prune old event queue rows while preserving subscriptions."""
    if keep_count is None:
        keep_count = _env_int(EVENT_KEEP_COUNT_ENV, object_events.DEFAULT_EVENT_KEEP_COUNT)
    if keep_seconds is None:
        keep_seconds = _env_int(EVENT_KEEP_SECONDS_ENV, object_events.DEFAULT_EVENT_KEEP_SECONDS)

    result = object_events.prune_events(
        base_dir=base_dir,
        keep_count=keep_count,
        keep_seconds=keep_seconds,
    )
    if result["deleted"]:
        log(f"Cleanup: removed {result['deleted']} expired event row(s)")
    return result


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        return default


# --- Compaction ---

def process_compactions(*, base_dir: Path | str = "data") -> dict | None:
    """Compact over-threshold append-mode collections on a timer.

    Runs at most once per DBBASIC_COMPACTION_INTERVAL_SECONDS (default
    3600 -- an hour), gated by a marker FILE (`.compaction_last_run` under
    `base_dir`) rather than an in-process variable like the event-cleanup
    pass above uses: a file marker survives a daemon restart, and if more
    than one daemon process ever points at the same data dir, whichever
    one's write lands last simply wins that interval's marker -- there is
    no harm in an occasional double-run of a compaction that is itself
    idempotent-per-collection (compact_collection on an already-compacted
    file is a correctly-reported no-op).

    Every collection whose schema currently declares "storage": "append"
    (object_records.list_append_collection_stats) is compacted when BOTH:
      - its physical row count is at or above DBBASIC_APPEND_COMPACT_
        MIN_ROWS (object_records.append_compact_min_rows -- the same
        floor object_records._maybe_flag_auto_compact uses for its own
        inline auto-compact trigger on ordinary writes), AND
      - its bloat_ratio is at or above DBBASIC_COMPACTION_BLOAT_RATIO
        (default 1.0 -- dead rows at least matching live rows).
    A stats entry this call can't get real numbers for (list_append_
    collection_stats defaults to allow_fold=True, so this is not expected
    in practice, but a None/estimated physical_rows or bloat_ratio is
    skipped rather than guessed at) is left alone; it will be reconsidered
    on the next interval.

    Each collection's compaction is wrapped in its own try/except: one
    collection failing (a lock contention, a mid-flight schema change, a
    permissions error) is logged and skipped, never allowed to stop the
    rest of the pass or propagate out of this function -- the daemon is
    an optional process (nothing else may depend on it running), and a
    single bad collection must not take an entire poll interval's worth
    of compaction down with it. The daemon's own main loop wraps this
    call in a try/except too, belt and suspenders.

    Returns None when the interval hasn't elapsed yet (no work attempted
    this call). Otherwise returns {"checked": <int>, "compacted": [{
    "collection", "rows_before", "rows_after", "bytes_before",
    "bytes_after"}, ...]} -- mainly for tests and manual/CLI invocation;
    the daemon's own loop only logs.
    """
    interval = _env_int(COMPACTION_INTERVAL_SECONDS_ENV, _DEFAULT_COMPACTION_INTERVAL_SECONDS)
    marker_path = Path(base_dir) / COMPACTION_MARKER_NAME
    now = time.time()
    try:
        last_run = marker_path.stat().st_mtime
    except OSError:
        last_run = 0.0

    if now - last_run < interval:
        return None

    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    bloat_threshold = _env_float(COMPACTION_BLOAT_RATIO_ENV, _DEFAULT_COMPACTION_BLOAT_RATIO)
    min_rows = object_records.append_compact_min_rows()

    try:
        stats = object_records.list_append_collection_stats(base_dir=base_dir)
    except Exception as e:
        log(f"Compaction: could not list append collections: {e}", "ERROR")
        return {"checked": 0, "compacted": []}

    compacted = []
    for entry in stats:
        collection = entry.get("collection")
        try:
            physical_rows = entry.get("physical_rows")
            bloat_ratio = entry.get("bloat_ratio")
            if physical_rows is None or bloat_ratio is None:
                continue
            if physical_rows < min_rows or bloat_ratio < bloat_threshold:
                continue

            summary = object_records.compact_collection(collection, base_dir=base_dir)
            log(
                f"Compaction: {collection} rows {summary['rows_before']}->"
                f"{summary['rows_after']}, bytes {summary['bytes_before']}->"
                f"{summary['bytes_after']}"
            )
            compacted.append({"collection": collection, **summary})
        except Exception as e:
            log(f"Compaction: {collection} failed: {e}", "ERROR")
            continue

    return {"checked": len(stats), "compacted": compacted}


# --- Stale-state auto-transition ---

def auto_transition_rules_from_env() -> list[dict]:
    """Parse DBBASIC_AUTO_TRANSITION_RULES into a list of clean rule dicts.

    Unset -> _DEFAULT_AUTO_TRANSITION_RULES (tasks' waiting_on_client ->
    approved after 48h). Set to "" or "[]" -> [] (the pass runs every
    interval, finds nothing configured, and logs a zero-work summary
    line rather than silently vanishing -- see process_stale_transitions).
    A malformed entry (missing string field, unparseable after_hours) is
    dropped with a warning rather than aborting the whole list; a
    malformed *list* (bad JSON, not a JSON array) disables every rule and
    is logged loudly, since silently falling back to the default here
    would hide a real configuration mistake.
    """
    raw = os.environ.get(AUTO_TRANSITION_RULES_ENV)
    if raw is None:
        raw = _DEFAULT_AUTO_TRANSITION_RULES
    text = raw.strip()
    if not text:
        return []

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        log(f"Auto-transition: {AUTO_TRANSITION_RULES_ENV} is not valid JSON, disabling: {e}", "ERROR")
        return []
    if not isinstance(parsed, list):
        log(f"Auto-transition: {AUTO_TRANSITION_RULES_ENV} must be a JSON list, disabling", "ERROR")
        return []

    rules = []
    for entry in parsed:
        if not isinstance(entry, dict):
            log(f"Auto-transition: skipping non-object rule: {entry!r}", "WARN")
            continue
        collection = entry.get("collection")
        field = entry.get("field")
        from_value = entry.get("from")
        to_value = entry.get("to")
        if not all(isinstance(v, str) and v for v in (collection, field, from_value, to_value)):
            log(f"Auto-transition: skipping malformed rule (missing collection/field/from/to): {entry!r}", "WARN")
            continue
        try:
            after_hours = float(entry.get("after_hours"))
        except (TypeError, ValueError):
            log(f"Auto-transition: skipping rule with invalid after_hours: {entry!r}", "WARN")
            continue
        rules.append({
            "collection": collection,
            "field": field,
            "from": from_value,
            "to": to_value,
            "after_hours": after_hours,
        })
    return rules


def _parse_iso_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _latest_field_entry_timestamps(
    collection: str, field: str, from_value: str, *, base_dir: Path | str
) -> dict[str, str]:
    """Best-effort record id -> timestamp of the most recent change that
    set `field` to `from_value`, built from ONE sequential read of the
    collection's record-change log (object_record_changes.CHANGES_FILE).

    This is the most accurate signal available for "how long has this
    record been sitting in this state": it answers exactly the question
    the FSM cares about, unlike a record's own `created_at` (when the row
    was first made, not when it entered THIS state) or a generic
    `updated_at` (bumped by any field edit, not just this one). It only
    stays cheap because it is read once per rule per pass -- not once per
    candidate record -- and the log is append-ordered, so a later entry
    for the same id simply overwrites an earlier one as this walks the
    file forward, leaving the most recent one behind.

    Returns {} when the log doesn't exist yet or can't be read; callers
    fall back to the record's own fields in that case (see
    _record_age_seconds).
    """
    try:
        path = object_record_changes.record_changes_file(collection, base_dir=base_dir)
    except object_collections.InvalidCollectionNameError:
        return {}
    if not path.exists():
        return {}

    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}

    timestamps: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        after = entry.get("after")
        if not isinstance(after, dict) or after.get(field) != from_value:
            continue
        record_id = entry.get("record_id")
        timestamp = entry.get("timestamp")
        if isinstance(record_id, str) and isinstance(timestamp, str):
            timestamps[record_id] = timestamp
    return timestamps


def _record_age_seconds(
    record: dict[str, str],
    record_id: str,
    change_timestamps: dict[str, str],
    *,
    now: datetime,
) -> float | None:
    """Return how long `record` has held its current value, in seconds, or
    None when no usable timestamp exists at all (caller skips the record
    rather than guessing).

    Preference order, documented honestly: the record-change log's entry
    for the change that set this record's field to its current value
    (most accurate -- see _latest_field_entry_timestamps), then an
    explicit `updated_at` field on the record itself (cheap, no schema in
    this codebase declares one yet, but a future one might), then
    `created_at` (tasks.json's only timestamp field today -- a real but
    honestly-worse proxy, since it marks row creation, not state entry).
    """
    for source in (
        change_timestamps.get(record_id),
        record.get("updated_at"),
        record.get("created_at"),
    ):
        parsed = _parse_iso_timestamp(source)
        if parsed is not None:
            return (now - parsed).total_seconds()
    return None


def _apply_auto_transition_rule(rule: dict, *, base_dir: Path | str) -> int:
    """Apply one rule and return the count of records actually moved.

    Every failure mode here is a skip, never an abort: an unknown
    collection (the owning package isn't installed) is logged once and
    skipped; a record with no usable timestamp is skipped; a record whose
    live value has already moved on since it was listed is skipped; and a
    write rejected by the schema (e.g. a transitions map that no longer
    allows this move) is logged and skipped, matching process_compactions'
    per-item isolation posture -- one bad record must never stop the rest
    of the rule, and one bad rule must never stop the rest of the pass.
    """
    collection = rule["collection"]
    field = rule["field"]
    from_value = rule["from"]
    to_value = rule["to"]
    after_hours = rule["after_hours"]

    try:
        records = object_records.read_collection_records(collection, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        if collection not in _WARNED_UNKNOWN_AUTO_TRANSITION_COLLECTIONS:
            log(
                f"Auto-transition: collection '{collection}' not found (package not "
                f"installed?), skipping rule -- will keep checking, logged once",
                "WARN",
            )
            _WARNED_UNKNOWN_AUTO_TRANSITION_COLLECTIONS.add(collection)
        return 0

    _WARNED_UNKNOWN_AUTO_TRANSITION_COLLECTIONS.discard(collection)

    candidates = [r for r in records if r.get(field) == from_value]
    if not candidates:
        return 0

    change_timestamps = _latest_field_entry_timestamps(collection, field, from_value, base_dir=base_dir)
    cutoff_seconds = after_hours * 3600.0
    now = datetime.now(timezone.utc)

    moved = 0
    for record in candidates:
        record_id = record.get("id")
        if not record_id:
            continue

        age_seconds = _record_age_seconds(record, record_id, change_timestamps, now=now)
        if age_seconds is None or age_seconds < cutoff_seconds:
            continue

        try:
            current = object_records.get_collection_record(collection, record_id, base_dir=base_dir)
        except object_records.RecordNotFoundError:
            continue  # deleted since the listing above
        if current.get(field) != from_value:
            continue  # moved on already -- someone/something got there first

        try:
            object_records.update_collection_record(
                collection, record_id, {field: to_value},
                base_dir=base_dir, actor=AUTO_TRANSITION_ACTOR,
            )
            moved += 1
        except Exception as e:
            log(
                f"Auto-transition: {collection}/{record_id} {field} "
                f"'{from_value}'->'{to_value}' failed: {e}",
                "ERROR",
            )
            continue

    return moved


REPLICATION_PRUNE_INTERVAL_SECONDS_ENV = object_replication_journal.PRUNE_INTERVAL_ENV
_last_replication_prune: dict[str, float] = {}


def process_replication_prune(*, base_dir: Path | str = "data", now: float | None = None) -> dict | None:
    """Keep the replication journal inside DBBASIC_REPLICATION_JOURNAL_MAX_BYTES
    (object_replication_journal.prune: whole oldest segments, never the
    active one, never one a settle may still read).

    Runs only with DBBASIC_ENABLE_REPLICATION on, only on a box whose
    replication/state.json says it is the primary (a follower or a fenced
    box keeps its journal as it is), and at most once per
    DBBASIC_REPLICATION_PRUNE_INTERVAL_SECONDS (default 60). With the flag
    off it touches nothing on disk. Returns None when it did not run, else
    prune()'s result."""
    if not object_replication_journal.enabled():
        return None
    key = str(base_dir)
    moment = time.time() if now is None else now
    # Parsed by the journal's one settings parser: "-5" or "soon" raises
    # here (and stopped the daemon at startup) instead of being read as some
    # other number nobody chose.
    interval = object_replication_journal.prune_interval_seconds()
    if moment - _last_replication_prune.get(key, float("-inf")) < interval:
        return None
    _last_replication_prune[key] = moment
    if not (object_replication_journal.replication_dir(base_dir)
            / object_replication_journal.STATE_FILE).exists():
        return None  # no journal yet
    state = object_replication_journal.read_state(base_dir)
    if not state or state.get("role") != object_replication_journal.ROLE_PRIMARY:
        return None
    result = object_replication_journal.prune(base_dir, roots=_object_roots())
    if result.get("deleted") or result.get("checkpointed"):
        log(f"Replication journal pruned: {len(result.get('deleted') or [])} segment(s) "
            f"deleted, oldest seq now {result.get('oldest_seq')}, "
            f"{result.get('bytes_after')} bytes"
            + (f"; checkpointed {', '.join(result['checkpointed'])}" if result.get("checkpointed") else ""))
    if result.get("pinned_by"):
        log(f"Replication journal over its bound, held by unsettled "
            f"{', '.join(result['pinned_by'])}: {result.get('errors') or ''}", "WARN")
    return result


def process_stale_transitions(*, base_dir: Path | str = "data") -> dict | None:
    """Auto-transition records that have sat in one FSM state too long.

    Runs at most once per DBBASIC_AUTO_TRANSITION_INTERVAL_SECONDS
    (default 3600) gated by a marker FILE (`.auto_transition_last_run`
    under `base_dir`), the same pattern process_compactions above uses
    and for the same reason: a file marker survives a daemon restart, so
    the 48-hour clock this pass exists to enforce is never quietly reset
    by a deploy.

    Rules come from DBBASIC_AUTO_TRANSITION_RULES (see
    auto_transition_rules_from_env), a compact JSON list of
    {"collection", "field", "from", "to", "after_hours"}. This pass ships
    ON by default -- the empty-env case still resolves to a real rule
    (tasks' waiting_on_client -> approved after 48h) -- because the
    predecessor system's version of this job was written but never
    scheduled, and 200+ records sat stranded as a result. Setting the env
    to "" or "[]" is how an operator opts back out.

    Every rule is applied independently and wrapped in its own try/except
    (_apply_auto_transition_rule already isolates per-record failures;
    this is belt and suspenders against a rule failing before it gets
    that far, e.g. a read_collection_records call raising something other
    than the two "not installed" exceptions it explicitly handles) --
    one bad rule is logged and skipped, never allowed to stop the rest of
    the pass.

    Always logs exactly one summary line per run (even a no-op run, with
    zero rules configured or zero records moved) so the pass's activity
    -- or deliberate silence -- is visible in the daemon's own log rather
    than something that has to be inferred. Returns None when the
    interval hasn't elapsed yet (no work attempted this call). Otherwise
    returns {"checked": <rule count>, "moved": <total records moved>,
    "rules": [{"collection", "field", "from", "to", "moved"}, ...]} --
    mainly for tests and manual/CLI invocation, matching
    process_compactions' contract.
    """
    interval = _env_int(AUTO_TRANSITION_INTERVAL_SECONDS_ENV, _DEFAULT_AUTO_TRANSITION_INTERVAL_SECONDS)
    marker_path = Path(base_dir) / AUTO_TRANSITION_MARKER_NAME
    now = time.time()
    try:
        last_run = marker_path.stat().st_mtime
    except OSError:
        last_run = 0.0

    if now - last_run < interval:
        return None

    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    rules = auto_transition_rules_from_env()
    rule_results = []
    total_moved = 0
    for rule in rules:
        try:
            moved = _apply_auto_transition_rule(rule, base_dir=base_dir)
        except Exception as e:
            log(
                f"Auto-transition: rule {rule['collection']}.{rule['field']} "
                f"'{rule['from']}'->'{rule['to']}' failed: {e}",
                "ERROR",
            )
            moved = 0
        total_moved += moved
        rule_results.append({
            "collection": rule["collection"],
            "field": rule["field"],
            "from": rule["from"],
            "to": rule["to"],
            "moved": moved,
        })

    log(f"Auto-transition: checked {len(rules)} rule(s), moved {total_moved} record(s)")
    return {"checked": len(rules), "moved": total_moved, "rules": rule_results}


# --- Rollups ---

def process_rollups(*, base_dir: Path | str = "data") -> dict | None:
    """Recompute every due, enabled rollup_definitions row.

    Rides this daemon's existing poll loop as one more pass
    (plan/vocabulary/14-rollup-spec.md's Dependencies: "No new daemon...
    process_rollups, alongside process_compactions"), but its due-gate is
    NOT the marker-file pattern process_compactions/process_stale_
    transitions use above: 14 is explicit that a rollup_definitions row
    already IS the natural place to hold that state (last_computed_at),
    unlike compaction's collection-wide pass, which has no equivalent
    per-collection record. So there's no marker file here and no fixed
    poll interval either -- each ENABLED definition is checked against
    its own last_computed_at/refresh_interval_seconds every call
    (object_rollups.is_definition_due), which is cheap (a timestamp
    comparison) for every definition that isn't due yet.

    Returns None when the block-wide `rollup_enabled` flag is off (14's
    Degradation: "the daemon's rollup pass is skipped entirely; existing
    target collections keep serving their last-computed data") or when
    the rollup_definitions collection doesn't exist yet (package not
    installed). Otherwise returns {"checked": <definitions considered>,
    "computed": [{"definition_id", "target_collection", "groups",
    "suppressed", ...}, ...]} -- computed only lists definitions that
    were actually due and enabled; a skipped/disabled/not-yet-due
    definition doesn't appear.

    Every definition's recompute is wrapped in its own try/except, same
    isolation pattern as process_compactions: one definition with a bad
    filter, a missing source collection, or a lock contention is logged
    and skipped, every other definition's pass proceeds.
    """
    if not object_rollups.rollup_pass_enabled(base_dir=base_dir):
        return None

    try:
        definitions = object_records.read_collection_records(
            object_rollups.ROLLUP_DEFINITIONS_COLLECTION, base_dir=base_dir
        )
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        return None

    now = datetime.now(timezone.utc)
    computed = []
    for definition in definitions:
        definition_id = definition.get("id") or "<unknown>"

        if not object_rollups.is_definition_enabled(definition):
            continue
        if not object_rollups.is_definition_due(definition, now=now):
            continue

        try:
            result = object_rollups.compute_rollup(definition, base_dir=base_dir)
        except Exception as e:
            log(f"Rollup: {definition_id} failed: {e}", "ERROR")
            continue

        try:
            object_records.update_collection_record(
                object_rollups.ROLLUP_DEFINITIONS_COLLECTION,
                definition_id,
                {"last_computed_at": result["computed_at"]},
                base_dir=base_dir,
                actor=object_rollups.ROLLUP_ACTOR,
                preserve_read_only=True,
            )
        except Exception as e:
            # The recompute itself already succeeded and is live in the
            # target collection; failing to stamp last_computed_at only
            # means this definition looks "due" again next call (a
            # harmless, self-correcting re-run), never lost or corrupted
            # data -- logged, not fatal to the rest of the pass.
            log(f"Rollup: {definition_id} computed but failed to stamp last_computed_at: {e}", "ERROR")

        log(
            f"Rollup: {definition_id} -> {result['target_collection']} "
            f"({result['groups']} group(s), {result['suppressed']} suppressed)"
        )
        computed.append(result)

    return {"checked": len(definitions), "computed": computed}


# --- Materialize ---

def process_materializations(*, base_dir: Path | str = "data") -> dict | None:
    """Generate every due, enabled, non-blocked scheduled/scheduled_fixed
    materialize_definitions row's output.

    Rides this daemon's existing poll loop as one more pass
    (plan/vocabulary/61-materialize-spec.md's Dependencies: "No new
    daemon... process_materializations, alongside process_compactions").
    Unlike process_rollups (whose due-gate lives entirely on the
    definition row, no marker file needed), 61's Events section asks for
    process_stale_transitions' marker-file-gated shape instead -- gated by
    DBBASIC_MATERIALIZE_INTERVAL_SECONDS (default 3600), marker file
    `.materialize_last_run` under `base_dir`, surviving a daemon restart
    the same way every other marker-gated pass does.

    Event-mode definitions (trigger.mode == "event") are never driven by
    this pass -- in v1 they run via materialize_run's manual path only
    (degrade-to-manual, per 61's Degradation section). The automatic
    on-create dispatch (materialize_seed's HANDLES) is deliberately NOT
    auto-wired: this pass does not rewrite materialize_seed's source to
    track the definition set. Rewriting an installed object at runtime --
    and doing it every poll -- is the wrong shape (expensive, surprising,
    self-modifying code); if auto-synced HANDLES is ever wanted it belongs
    in a deliberate scheduled job with its own tests, not the poll loop.
    materialize_seed ships inert (HANDLES == []); the event-dispatch logic
    it would call still exists and is tested, ready for that future
    mechanism or a manual wiring.

    For each enabled, non-blocked, due scheduled/scheduled_fixed
    definition: object_materialize.generate_definition reads
    source_collection outside row-filters (daemon posture, same as
    compaction/rollup/auto-transition), computes the due (source row,
    period) set from first principles every call (never trusting a
    row's own next_run/last_run as the correctness mechanism -- see that
    module's docstring), and for each checks the deterministic header id
    in output_collection: missing -> generate, present -> skip, not an
    error.

    Two-level isolation, per 61's Events section (drawn from process_
    stale_transitions' _apply_auto_transition_rule, not process_rollups'
    per-definition-only isolation): one bad DEFINITION (a malformed
    mapping, a missing source/output/child collection) is caught here and
    never stops any other definition; one bad SOURCE ROW within an
    otherwise-good definition is caught inside object_materialize.
    generate_config and surfaces as one entry in that definition's own
    "errors" list, never stopping any other row in the same definition.

    A missing source/output/child collection is logged once per process
    (object_materialize.MissingCollectionError, warned-once via
    _WARNED_UNKNOWN_MATERIALIZE_COLLECTIONS) -- mirrors process_stale_
    transitions' _WARNED_UNKNOWN_AUTO_TRANSITION_COLLECTIONS exactly, to
    avoid re-logging every poll interval.

    Always logs exactly one summary line per run, even a no-op run
    (`"Materialize: checked N definition(s), generated M record(s),
    skipped K already-generated"`) -- every sibling pass's "activity or
    deliberate silence is visible in the daemon log" convention.

    Returns None when the block-wide `materialize_enabled` flag is off,
    the materialize_definitions collection doesn't exist yet (package not
    installed), or the interval hasn't elapsed. Otherwise returns
    {"checked": <definitions considered>, "generated": <total records>,
    "skipped_already_generated": <total>, "results": [...]}.
    """
    if not object_materialize.materialize_pass_enabled(base_dir=base_dir):
        return None

    interval = _env_int(MATERIALIZE_INTERVAL_SECONDS_ENV, _DEFAULT_MATERIALIZE_INTERVAL_SECONDS)
    marker_path = Path(base_dir) / MATERIALIZE_MARKER_NAME
    now_ts = time.time()
    try:
        last_run = marker_path.stat().st_mtime
    except OSError:
        last_run = 0.0

    if now_ts - last_run < interval:
        return None

    try:
        definitions = object_records.read_collection_records(
            object_materialize.MATERIALIZE_DEFINITIONS_COLLECTION, base_dir=base_dir
        )
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        return None

    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now_ts))

    now = datetime.now(timezone.utc)
    total_generated = 0
    total_skipped = 0
    results = []

    for definition in definitions:
        definition_id = definition.get("id") or "<unknown>"

        if object_materialize.is_definition_blocked(definition):
            continue
        if not object_materialize.is_definition_enabled(definition):
            continue
        if not object_materialize.is_definition_due(definition, now=now):
            continue

        try:
            config = object_materialize.parse_definition(definition, base_dir=base_dir)
        except object_materialize.MissingCollectionError as e:
            if definition_id not in _WARNED_UNKNOWN_MATERIALIZE_COLLECTIONS:
                log(
                    f"Materialize: {definition_id} references missing {e.role} collection "
                    f"'{e.collection}' (package not installed?), skipping -- will keep "
                    "checking, logged once",
                    "WARN",
                )
                _WARNED_UNKNOWN_MATERIALIZE_COLLECTIONS.add(definition_id)
            continue
        except Exception as e:
            log(f"Materialize: {definition_id} failed: {e}", "ERROR")
            continue

        if config.trigger_mode == "event":
            continue  # event-mode definitions are driven by dispatch/manual only

        _WARNED_UNKNOWN_MATERIALIZE_COLLECTIONS.discard(definition_id)

        try:
            result = object_materialize.generate_config(config, base_dir=base_dir, now=now)
        except Exception as e:
            log(f"Materialize: {definition_id} failed: {e}", "ERROR")
            continue

        for error in result["errors"]:
            log(
                f"Materialize: {definition_id} source={error['source_id']} "
                f"period={error['period_start']} failed: {error['error']}",
                "ERROR",
            )

        try:
            object_records.update_collection_record(
                object_materialize.MATERIALIZE_DEFINITIONS_COLLECTION,
                definition_id,
                {"last_run_at": _now_iso_utc()},
                base_dir=base_dir,
                actor=config.actor,
                preserve_read_only=True,
            )
        except Exception as e:
            # The generation itself already succeeded (whatever was due is
            # live in output_collection); failing to stamp last_run_at only
            # means this definition looks "due" again next call -- a
            # harmless, self-correcting re-run (the deterministic header id
            # is still the real gate), never lost or corrupted data.
            log(f"Materialize: {definition_id} ran but failed to stamp last_run_at: {e}", "ERROR")

        total_generated += result["generated"]
        total_skipped += result["skipped_already_generated"]
        results.append(result)

    log(
        f"Materialize: checked {len(definitions)} definition(s), generated "
        f"{total_generated} record(s), skipped {total_skipped} already-generated"
    )
    return {
        "checked": len(definitions),
        "generated": total_generated,
        "skipped_already_generated": total_skipped,
        "results": results,
    }


def _now_iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --- Object Execution ---

def _execute_target(runtime: ObjectRuntime, object_id: str, method: str, payload: dict):
    """Load and execute a target object.

    A stored schedule or queue payload never carries a caller: whoever
    wrote the row cannot make the target believe a signed-in user or an
    address asked. The object runs as itself (no _identity, _client_ip
    None), as for named schedules (docs/runtime-contract.md)."""
    clean = dict(payload) if isinstance(payload, dict) else {}
    clean.pop("_identity", None)
    clean["_client_ip"] = None
    request = ObjectExecutionRequest(object_id=object_id, method=method, payload=clean)
    result = execute_object(runtime, request)
    if not result.ok:
        if result.error and result.error.type == "ObjectNotFoundError":
            raise FileNotFoundError(result.error.message)
        raise ObjectExecutionFailure(result)
    return result.result


def _find_object_file(object_id: str) -> Path | None:
    """Find the .py file for an object ID."""
    return resolve_object_id(object_id)


def process_notifications(*, base_dir: Path | str = "data") -> dict | None:
    """12 notify: turn new record-change events into notifications.

    Polls the record-change log rather than riding synchronous HANDLES
    dispatch -- HANDLES is gated behind DBBASIC_ENABLE_EVENT_HANDLERS (off in
    prod) and we deliberately don't rewrite installed objects to track dynamic
    event sets (see object_notify's docstring). Reads each watched collection's
    change entries newer than the cursor, matches them against enabled
    notify_rules (object_notify), and appends a notifications row per resolved
    recipient. At-least-once: a crash between writing a notification and
    advancing the cursor re-notifies, the delivery bar 12/01 accept.

    Returns None when notify is disabled or there are no rules; otherwise
    {"changes": <processed>, "notifications": <written>}.
    """
    if not object_notify.notify_pass_enabled(base_dir=base_dir):
        return None
    try:
        rules = object_records.read_collection_records(
            object_notify.NOTIFY_RULES_COLLECTION, base_dir=base_dir
        )
    except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError):
        return None
    enabled = [r for r in rules if str(r.get("enabled", "true")).strip().lower() not in {"off", "false", "0", "no"}]
    if not enabled:
        return None

    cursor_path = Path(base_dir) / NOTIFY_CURSOR_NAME
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        cursor = cursor_path.read_text().strip()
    except OSError:
        cursor = ""
    if not cursor:
        # First run: stamp at now, notify only on FUTURE changes (never
        # backfill the entire history).
        cursor_path.parent.mkdir(parents=True, exist_ok=True)
        cursor_path.write_text(now_iso)
        return None

    try:
        known = {c.get("name") for c in object_collections.list_collections(base_dir=base_dir) if c.get("name")}
    except (OSError, ValueError):
        known = set()
    watched = object_notify.watched_collections(enabled, known)

    # Gather every change newer than the cursor, across watched collections.
    fresh: list[dict] = []
    for collection in watched:
        try:
            payload = object_record_changes.list_record_changes(collection, base_dir=base_dir, limit=1000)
        except (object_collections.CollectionNotFoundError, object_collections.InvalidCollectionNameError, OSError, ValueError):
            continue
        for change in payload.get("changes") or []:
            ts = str(change.get("timestamp") or "")
            if ts > cursor:
                fresh.append(change)
    fresh.sort(key=lambda c: str(c.get("timestamp") or ""))

    written = 0
    emailed = 0
    max_ts = cursor
    for change in fresh:
        # Per-change try/except: one malformed rule or change never stops the
        # rest, and the cursor still advances past it (never re-storming).
        try:
            for rule in enabled:
                for note in object_notify.notifications_for_change(rule, change, base_dir=base_dir):
                    object_records.create_collection_record(
                        object_notify.NOTIFICATIONS_COLLECTION, note,
                        base_dir=base_dir, actor=object_notify.DEFAULT_ACTOR,
                    )
                    written += 1
                # The email channel rides the GENERIC 01 outbox (object_email),
                # never the private mail package -- notify depends only on the
                # open adapter; whatever SMTP relay is configured delivers it.
                for intent in object_notify.email_intents_for_change(rule, change, base_dir=base_dir):
                    if _enqueue_notify_email(intent, base_dir=base_dir):
                        emailed += 1
        except Exception as exc:  # noqa: BLE001 -- isolate one bad change
            log(f"Notify: change {change.get('change_id')} failed: {exc}", "ERROR")
        ts = str(change.get("timestamp") or "")
        if ts > max_ts:
            max_ts = ts

    if max_ts != cursor:
        cursor_path.write_text(max_ts)
    if fresh or written or emailed:
        log(f"Notify: processed {len(fresh)} change(s), wrote {written} notification(s), queued {emailed} email(s)")
    return {"changes": len(fresh), "notifications": written, "emails": emailed}


def _enqueue_notify_email(intent: dict, *, base_dir: Path | str) -> bool:
    """Map a notify email intent's user_id to an address and enqueue it into the
    generic 01 outbox. Returns False (skips) when the user has no address on
    file or the email_outbox isn't installed -- email is best-effort, never
    blocks the in_app write."""
    try:
        user = object_identity.get_user(intent["user_id"], base_dir=base_dir)
    except (object_identity.UserNotFoundError, OSError, ValueError):
        return False
    address = (user.get("email") or "").strip()
    if not address:
        return False
    try:
        object_email.enqueue(
            address, intent.get("subject") or "", intent.get("body") or "",
            source_object_id="notify",
            extra={"user_id": intent["user_id"], "target": intent.get("target", "")},
            base_dir=base_dir,
        )
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError):
        return False  # app-email not installed -> email delivery unavailable
    return True


# 01 email adapter: rolling per-minute send-rate window, persisted as JSON
# ({window_start, sent_count}) so it survives a daemon restart -- the same
# "cheap state outside the collection" shape process_compactions' marker uses.
EMAIL_RATE_MARKER_NAME = ".email_rate_window"
# Whether we've already logged "SMTP not configured" this process. The pass
# runs every tick (it's one cheap collection read) but must not repeat the
# line every poll -- matching process_scheduler/process_queue when their own
# trigger object is absent.
_EMAIL_UNCONFIGURED_WARNED = False


def _read_email_rate_window(base_dir: Path | str) -> dict | None:
    try:
        return json.loads((Path(base_dir) / EMAIL_RATE_MARKER_NAME).read_text())
    except (OSError, ValueError):
        return None


def _write_email_rate_window(base_dir: Path | str, window: dict) -> None:
    path = Path(base_dir) / EMAIL_RATE_MARKER_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(window))


def process_email_outbox(*, base_dir: Path | str = "data") -> dict | None:
    """01 email adapter: drain the email_outbox queue.

    Every tick, delivers the `queued` rows that are due (`next_attempt_at`
    arrived) up to DBBASIC_SMTP_BATCH_SIZE, bounded by a rolling per-minute
    rate window. Each send's outcome is written back onto its row: `sent`, or
    `queued` again with a backed-off `next_attempt_at` and `last_error` (a
    transient failure), or `dead` (a permanent SMTP error, or retries
    exhausted). Per-message try/except -- one bad send never blocks the batch,
    matching process_compactions' per-item isolation.

    Returns None when email is disabled (feature flag), unconfigured (no SMTP
    mode / host -- everything just keeps queuing, fully inspectable), or the
    email_outbox collection isn't installed. Otherwise a small summary dict.
    """
    global _EMAIL_UNCONFIGURED_WARNED
    if not object_email.email_pass_enabled(base_dir=base_dir):
        return None

    config = object_email.smtp_config_from_env()
    if not config.configured:
        if not _EMAIL_UNCONFIGURED_WARNED:
            log("Email: SMTP not configured (DBBASIC_SMTP_MODE) -- outbound mail is queuing only")
            _EMAIL_UNCONFIGURED_WARNED = True
        return None
    _EMAIL_UNCONFIGURED_WARNED = False  # configured again -> re-warn if it flips back

    try:
        records = object_records.read_collection_records(
            object_email.OUTBOX_COLLECTION, base_dir=base_dir
        )
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError, OSError, ValueError):
        return None

    now = datetime.now(timezone.utc)
    due = [r for r in records if object_email.is_due(r, now)]
    if not due:
        return {"attempted": 0, "sent": 0, "dead": 0}
    # Oldest-scheduled first, so a backlog drains fairly rather than starving
    # the earliest-queued behind newer arrivals.
    due.sort(key=lambda r: (str(r.get("next_attempt_at") or ""), str(r.get("created_at") or "")))

    window = object_email.rate_window_reset(_read_email_rate_window(base_dir), time.time())
    sender = object_email.sender_for(config)
    attempted = sent = dead = rate_limited = 0

    import object_replication

    for record in due[:config.batch_size]:
        # Asked before every message: a box fenced while this pass runs
        # sends nothing more (the rows are the new primary's to send).
        if not object_replication.may_react(base_dir, row_state=True):
            break
        if window["sent_count"] >= config.rate_limit:
            rate_limited += 1
            continue  # left `queued`; a scheduling skip is not a delivery attempt
        try:
            update = object_email.attempt_delivery(record, config, sender=sender, now=now)
        except Exception as exc:  # noqa: BLE001 -- isolate one bad message
            log(f"Email: message {record.get('id')} delivery raised: {exc}", "ERROR")
            continue
        window["sent_count"] += 1  # a network attempt was made (success or not)
        attempted += 1
        try:
            object_records.update_collection_record(
                object_email.OUTBOX_COLLECTION, record["id"], update,
                base_dir=base_dir, actor=object_email.DEFAULT_ACTOR,
                preserve_read_only=True,
            )
        except Exception as exc:  # noqa: BLE001
            # The send already happened; failing to record the outcome only
            # risks an at-least-once re-send next tick -- the delivery bar 01
            # accepts, never lost data.
            log(f"Email: message {record.get('id')} sent but status write failed: {exc}", "ERROR")
        if update.get("status") == object_email.STATUS_SENT:
            sent += 1
        elif update.get("status") == object_email.STATUS_DEAD:
            dead += 1

    _write_email_rate_window(base_dir, window)
    if attempted or rate_limited:
        extra = f", {rate_limited} rate-limited" if rate_limited else ""
        log(f"Email: attempted {attempted} ({sent} sent, {dead} dead){extra}")
    return {"attempted": attempted, "sent": sent, "dead": dead, "rate_limited": rate_limited}


CHANGE_LOG_RETENTION_MARKER_NAME = ".change_log_retention_last_run"
CHANGE_LOG_RETENTION_INTERVAL_ENV = "DBBASIC_CHANGE_LOG_RETENTION_INTERVAL_SECONDS"
_DEFAULT_CHANGE_LOG_RETENTION_INTERVAL = 21600  # 6h -- rewriting every log is not cheap


def process_change_log_retention(*, base_dir: Path | str = "data") -> dict | None:
    """Rotate, archive and (only if asked) remove record change logs.

    Returns None when no policy is configured or the pass is not due.
    Off unless an operator sets a retention window or an entry cap: a
    change log IS the audit trail, and deciding how much of it to keep is
    not a decision a daemon makes on somebody's behalf.

    When it IS configured, expired entries are ARCHIVED by default rather
    than deleted -- rotated into a timestamped gzip segment beside the log
    (object_record_changes.prune_all_record_changes). Somebody asking for
    a smaller hot file has not asked to lose the history, and the hot file
    is the only part that costs anything: it is what every feed render
    reads. On the box that motivated this, 1.1GB of logs became 22MB hot
    plus a 115MB archive with all 1.7 million entries still in it.

    Runs on a 6h marker, the same shape as the analytics retention pass,
    because rewriting every collection's log is not something to do on a
    tick -- the first live sweep took three minutes.
    """
    policy = object_record_changes.retention_policy()
    if not policy["days"] and not policy["max_entries"]:
        return None

    marker_path = Path(base_dir) / CHANGE_LOG_RETENTION_MARKER_NAME
    interval = _env_int(CHANGE_LOG_RETENTION_INTERVAL_ENV,
                        _DEFAULT_CHANGE_LOG_RETENTION_INTERVAL)
    now = time.time()
    try:
        if now - marker_path.stat().st_mtime < interval:
            return None
    except OSError:
        pass  # no marker yet -> run now
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    try:
        result = object_record_changes.prune_all_record_changes(
            base_dir=base_dir,
            days=policy["days"],
            max_entries=policy["max_entries"],
            archive=policy["archive"],
            keep_archives=policy["keep_archives"],
        )
    except OSError:
        return None
    if result.get("removed"):
        verb = "archived" if policy["archive"] else "removed"
        log(f"Change logs: {verb} {result['removed']} entr(ies) across "
            f"{result['collections']} log(s)")
    return result


RESTORE_POINT_RETENTION_MARKER_NAME = ".restore_point_retention_last_run"
RESTORE_POINT_RETENTION_INTERVAL_ENV = "DBBASIC_RESTORE_POINT_RETENTION_INTERVAL_SECONDS"
RESTORE_POINT_KEEP_LAST_ENV = "DBBASIC_RESTORE_POINT_KEEP_LAST"
RESTORE_POINT_KEEP_DAYS_ENV = "DBBASIC_RESTORE_POINT_KEEP_DAYS"
RESTORE_POINT_MAX_BYTES_ENV = "DBBASIC_RESTORE_POINT_MAX_BYTES"
_DEFAULT_RESTORE_POINT_INTERVAL = 21600            # 6h, like the other sweeps
_DEFAULT_RESTORE_POINT_KEEP_LAST = 20
_DEFAULT_RESTORE_POINT_KEEP_DAYS = 7


def process_restore_point_retention(*, base_dir: Path | str = "data") -> dict | None:
    """Sweep AUTOMATIC restore points. Never touches a manual backup.

    ON BY DEFAULT, which is the opposite of the change-log pass above, and
    the difference is who asked for the files. A change log IS the audit
    trail, so how much to keep is not a decision a daemon makes on
    somebody's behalf. Restore points are scaffolding the server writes for
    itself before every package install -- nobody asked for them, and the
    hundredth-oldest one from three weeks ago is worth nothing.

    The box that motivated this had 157 of them at ~91MB, 14.3GB against
    4.0GB free, on a machine also serving production, with 93 written in
    the preceding two days. Left alone it fills the disk in about a day,
    and a full disk on that box takes production down with it. That is the
    fourth time this shape of bug has appeared here (page_views, restore
    points, change logs, restore points again).

    Keeps the newest DBBASIC_RESTORE_POINT_KEEP_LAST (default 20) and
    anything younger than DBBASIC_RESTORE_POINT_KEEP_DAYS (default 7), so
    a burst of installs in one afternoon cannot evict the morning's safety
    net. Setting KEEP_LAST to 0 does NOT disable the sweep -- the floor is
    object_backup_index.MIN_KEEP -- because sweeping to the bone would
    remove the very safety net this feature exists to provide.

    The BUDGET (DBBASIC_RESTORE_POINT_MAX_BYTES, default 2GB) is what
    actually bounds the disk, and it outranks the window. A first cut of
    this pass had only a count and an age window; a dry run on the real box
    freed 78MB of 14.3GB, because 93 archives were two days old and the
    window protected them all. Count and age cannot bound bytes.
    """
    marker_path = Path(base_dir) / RESTORE_POINT_RETENTION_MARKER_NAME
    interval = _env_int(RESTORE_POINT_RETENTION_INTERVAL_ENV,
                        _DEFAULT_RESTORE_POINT_INTERVAL)
    now = time.time()
    try:
        if now - marker_path.stat().st_mtime < interval:
            return None
    except OSError:
        pass  # no marker yet -> run now
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    try:
        result = object_backup_index.prune_backups(
            data_dir=base_dir,
            keep_last=_env_int(RESTORE_POINT_KEEP_LAST_ENV,
                               _DEFAULT_RESTORE_POINT_KEEP_LAST),
            keep_newer_than_days=_env_int(RESTORE_POINT_KEEP_DAYS_ENV,
                                          _DEFAULT_RESTORE_POINT_KEEP_DAYS),
            max_total_bytes=_env_int(
                RESTORE_POINT_MAX_BYTES_ENV,
                object_backup_index.DEFAULT_MAX_TOTAL_BYTES),
        )
    except OSError:
        return None
    if result.get("removed"):
        freed_mb = int(result["freed_bytes"]) // (1024 * 1024)
        log(f"Restore points: removed {result['removed']} archive(s), "
            f"freed {freed_mb}MB, kept {result['kept']} "
            f"(+{result['protected']} manual, never swept)")
    for problem in result.get("errors") or []:
        log(f"Restore points: could not remove {problem}", "ERROR")
    return result


def _log_backup_outcome(kind: str, outcome: dict) -> None:
    """The daemon's line for a finished scheduled backup or restore test.
    A failure is an ERROR line naming why; a backup whose restore test
    failed is an ERROR too, never an INFO line that happens to mention it."""
    if kind == "backup":
        if not outcome.get("ok"):
            log(f"Backup: FAILED: {outcome.get('error')}", "ERROR")
            return
        test = outcome.get("restore_test") or {}
        line = (f"Backup: {outcome.get('name')} -- {outcome.get('files')} file(s), "
                f"{object_backup_schedule._mb(outcome.get('bytes'))} "
                f"({outcome.get('linked')} linked, {outcome.get('copied')} copied, "
                f"{object_backup_schedule._mb(outcome.get('copied_bytes'))} written) "
                f"in {outcome.get('total_seconds')}s")
        if outcome.get("pruned"):
            line += f"; pruned {len(outcome['pruned'])} old snapshot(s)"
        if test.get("ok"):
            log(line + "; restore test ok")
        else:
            log(line + f"; restore test FAILED: {'; '.join(test.get('errors') or [])}", "ERROR")
        for warning in outcome.get("warnings") or []:
            log(f"Backup: {warning}", "WARN")
        after = outcome.get("after_command") or {}
        if after and not after.get("ok"):
            log(f"Backup: after-command FAILED: {after.get('error')}", "ERROR")
        return
    if outcome.get("ok"):
        log(f"Backup restore test: {outcome.get('snapshot')} ok")
    else:
        log(f"Backup restore test: FAILED: "
            f"{'; '.join(outcome.get('errors') or [outcome.get('error') or 'unknown'])}", "ERROR")


def process_scheduled_backup(*, base_dir: Path | str = "data", objects_dir=None):
    """Start a scheduled backup when one is due; return its thread or None.

    OFF unless DBBASIC_BACKUP_DESTINATION names a destination
    (object_backup_schedule has the why of everything else). On a thread,
    because copying a large box takes minutes and the scheduler, queue and
    event passes must not stop for it -- the one thing worse than no backup
    is a backup that silently stalls the invoices. One run at a time per
    process (start_in_background) and per destination (its flock), so the
    server's "back up now" and this pass cannot collide.
    """
    if not object_backup_schedule.due(base_dir):
        return None
    return object_backup_schedule.start_in_background(
        "backup", base_dir, objects_dir=objects_dir, on_done=_log_backup_outcome)


ANALYTICS_RETENTION_MARKER_NAME = ".analytics_retention_last_run"
ANALYTICS_RETENTION_INTERVAL_ENV = "DBBASIC_ANALYTICS_RETENTION_INTERVAL_SECONDS"
_DEFAULT_ANALYTICS_RETENTION_INTERVAL = 21600  # 6h -- a rewrite of a big file isn't cheap


def process_analytics_retention(*, base_dir: Path | str = "data") -> dict | None:
    """Age page_views rows out past the retention window, bounding the file.

    page_views is the platform's heaviest write path and a pure event log --
    id-fold compaction can't shrink it (nothing is superseded), so retention is
    a time-windowed rewrite (object_records.prune_collection_records). Gated by
    a marker file + interval (default 6h), the same shape process_compactions
    uses -- a rewrite of a massive file is not something to do every tick.

    Returns None when disabled/not-due/not-installed; else the prune summary.
    """
    if not object_analytics.analytics_enabled():
        return None

    marker_path = Path(base_dir) / ANALYTICS_RETENTION_MARKER_NAME
    interval = _env_int(ANALYTICS_RETENTION_INTERVAL_ENV, _DEFAULT_ANALYTICS_RETENTION_INTERVAL)
    now = time.time()
    try:
        if now - marker_path.stat().st_mtime < interval:
            return None
    except OSError:
        pass  # no marker yet -> run now
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    days = object_analytics.retention_days()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat().replace("+00:00", "Z")
    cap = object_analytics.max_rows()
    try:
        result = object_records.prune_collection_records(
            object_analytics.PAGE_VIEWS_COLLECTION,
            keep_newer_than=cutoff, timestamp_field="created_at",
            # Two bounds, because a retention window says how far back to
            # keep and nothing at all about how much can arrive inside it.
            keep_last=(cap or None),
            base_dir=base_dir,
        )
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError, OSError, ValueError):
        return None
    if result.get("pruned"):
        bound = f"older than {days}d" + (f" or beyond {cap} rows" if cap else "")
        log(f"Analytics: pruned {result['removed']} page_view(s) {bound} "
            f"({result['rows_before']} -> {result['rows_after']})")
    return result


ATTENTION_SOURCES_COLLECTION = "attention_sources"
ATTENTION_COUNTS_COLLECTION = "attention_counts"
ATTENTION_MARKER_NAME = ".attention_last_run"
ATTENTION_INTERVAL_ENV = "DBBASIC_ATTENTION_INTERVAL_SECONDS"
# Five minutes. A count that is five minutes stale is fine -- nobody
# confirms a receipt in the seconds after it lands -- and the page says
# how old the number is rather than implying it is live.
_DEFAULT_ATTENTION_INTERVAL = 300
ATTENTION_ACTOR = "daemon:attention"
ATTENTION_METHOD = "COUNT"
_ATTENTION_DETAIL_LIMIT = 200
_ATTENTION_ERROR_LIMIT = 400
_TRUE_TEXT = ("true", "1", "yes", "on")


def _attention_text(value) -> str:
    return str(value if value is not None else "").strip()


def _attention_count_value(answer) -> int:
    """The integer a provider promised, or a refusal to guess.

    Raises ValueError rather than coercing, because every coercion here is
    a way for a broken provider to look like an empty queue. A provider
    that answers with a string, a float, a bool, or nothing at all has a
    bug, and the only useful thing to do with it is say so.
    """
    if not isinstance(answer, dict):
        raise ValueError(f"provider returned {type(answer).__name__}, expected an object")
    if "count" not in answer:
        raise ValueError("provider returned no 'count'")
    count = answer["count"]
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError(f"provider returned a {type(count).__name__} count, expected an integer")
    if count < 0:
        raise ValueError(f"provider returned a negative count: {count}")
    return count


def process_attention(*, base_dir: Path | str = "data") -> dict | None:
    """Run every declared attention provider and write the counts down.

    Packages declare what "needs a human" means in their own domain
    (object_packages' `attention` section -> the attention_sources
    collection). This pass executes each declaration's object with method
    COUNT -- a distinct verb, so the same object may also expose GET or
    POST for a person -- and stores the answer in attention_counts, which
    is the one small table the home page and the app list read.

    **Why a rollup and not a live fold.** Because folding a dozen
    collections on every home render is how a home page becomes the
    slowest page, and worse than slow: this box went to 675MB resident and
    started swapping because something folded a big collection on a timer.
    A home screen that folds a dozen collections per render is that exact
    mistake with a nicer name -- and it makes the front page's cost grow
    with the number of installed packages, which is the one place cost
    must not grow. The pass is marker-gated (DBBASIC_ATTENTION_INTERVAL_
    SECONDS, default 300) like process_compactions and
    process_materializations, so the page's cost is one small read no
    matter how many apps declare a queue, and the staleness is bounded and
    stated rather than pretended away.

    **A broken provider must look broken, never look calm.** A provider
    that raises, or answers with something that is not an integer, has its
    `error` written and its PREVIOUS count kept. Zeroing it would report
    an empty queue when what actually happened is that nobody looked, and
    a queue that looks handled is the single worst thing this table could
    say. `computed_at` is left at the last SUCCESSFUL run for the same
    reason: the age on the page should describe the number, not the
    attempt.

    Zero counts are written and kept. The absence of a row means nobody
    has ever run the provider, which is a different fact from "the queue
    is empty", and only the surfaces decide that zeros are not news.

    A source the operator muted is not executed at all, and its stored
    count is removed -- a muted queue should cost nothing and show
    nothing, and leaving the last number behind would show a stale one.

    Returns None when the collection is not installed (app-nav absent) or
    the interval has not elapsed; otherwise a summary of the pass.
    """
    try:
        sources = object_records.read_collection_records(
            ATTENTION_SOURCES_COLLECTION, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError, OSError, ValueError):
        return None
    if not sources:
        return None

    marker_path = Path(base_dir) / ATTENTION_MARKER_NAME
    interval = _env_int(ATTENTION_INTERVAL_ENV, _DEFAULT_ATTENTION_INTERVAL)
    now = time.time()
    try:
        if now - marker_path.stat().st_mtime < interval:
            return None
    except OSError:
        pass  # no marker yet -> run now
    marker_path.parent.mkdir(parents=True, exist_ok=True)
    marker_path.write_text(str(now))

    try:
        from python_object_runtime import PythonObjectRuntime
    except ImportError:
        return None
    runtime = PythonObjectRuntime(base_dir=str(base_dir))

    try:
        existing = {row["id"]: row for row in object_records.read_collection_records(
            ATTENTION_COUNTS_COLLECTION, base_dir=base_dir) if row.get("id")}
    except (object_collections.CollectionNotFoundError,
            object_collections.InvalidCollectionNameError, OSError, ValueError):
        # The counts collection is what this pass exists to write. Without
        # it there is nowhere to put an answer, so there is no point
        # running any provider.
        return None

    computed_at = datetime.now(timezone.utc).isoformat()
    counted = failed = muted = skipped_declared = 0

    for source in sources:
        source_id = _attention_text(source.get("id"))
        if not source_id:
            continue
        live = existing.get(source_id)

        # A declared count (`collection` + `where`, object_attention) is
        # counted for each viewer when it is shown, over the rows that
        # viewer may read, and never here: a number computed with no
        # viewer is exactly what it replaced. A row left by the provider it
        # replaced is removed like a muted one, because attention_counts is
        # readable by every signed-in user and that global number is not.
        declared = bool(_attention_text(source.get("collection")))
        if declared:
            skipped_declared += 1
        if declared or _attention_text(source.get("operator_muted")).lower() in _TRUE_TEXT:
            if not declared:
                muted += 1
            if live is not None:
                try:
                    object_records.delete_collection_record(
                        ATTENTION_COUNTS_COLLECTION, source_id,
                        base_dir=base_dir, actor=ATTENTION_ACTOR)
                except Exception:  # noqa: BLE001 -- a stuck row must not stop the pass
                    pass
            continue

        row = {
            "source_id": source_id,
            "label": _attention_text(source.get("label")),
            "path": _attention_text(source.get("path")),
            "nav_id": _attention_text(source.get("nav_id")),
            "group": _attention_text(source.get("group")) or "Apps",
            "severity": _attention_text(source.get("severity")) or "normal",
        }

        object_id = _attention_text(source.get("object_id"))
        try:
            answer = _execute_target(runtime, object_id, ATTENTION_METHOD, {})
            count = _attention_count_value(answer)
        except Exception as exc:  # noqa: BLE001 -- one bad provider must not blind the rest
            failed += 1
            log(f"Attention: {source_id} ({object_id}) failed: {exc}", "ERROR")
            row["error"] = f"{type(exc).__name__}: {exc}"[:_ATTENTION_ERROR_LIMIT]
            # The previous number survives, and so does its timestamp: an
            # unanswered question is not the answer zero.
            row["count"] = _attention_text((live or {}).get("count")) or "0"
            row["detail"] = _attention_text((live or {}).get("detail"))
            row["computed_at"] = _attention_text((live or {}).get("computed_at"))
        else:
            counted += 1
            row["count"] = str(count)
            row["detail"] = _attention_text(answer.get("detail"))[:_ATTENTION_DETAIL_LIMIT]
            row["error"] = ""
            row["computed_at"] = computed_at

        try:
            if live is None:
                object_records.create_collection_record(
                    ATTENTION_COUNTS_COLLECTION, {"id": source_id, **row},
                    base_dir=base_dir, actor=ATTENTION_ACTOR)
            elif any(_attention_text(live.get(field)) != row[field] for field in row):
                object_records.update_collection_record(
                    ATTENTION_COUNTS_COLLECTION, source_id, row,
                    base_dir=base_dir, actor=ATTENTION_ACTOR, preserve_read_only=True)
        except Exception as exc:  # noqa: BLE001
            log(f"Attention: {source_id} count could not be stored: {exc}", "ERROR")

    if counted or failed:
        log(f"Attention: counted {counted} queue(s)"
            + (f", {failed} provider(s) failed" if failed else "")
            + (f", {muted} muted" if muted else ""))
    summary = {"sources": len(sources), "counted": counted, "failed": failed, "muted": muted}
    if skipped_declared:
        # Counted per viewer when shown (object_attention), not here.
        summary["declared"] = skipped_declared
    return summary


def _connector_package_roots() -> list[str]:
    """Package source roots the reconcile pass loads connectors from, private
    overlay first -- mirrors object_server's resolution so a private connector
    (e.g. Mailcow, in packages-private/) is found on the deployment where it is
    installed, and a private declaration shadows an open one for a collection."""
    roots: list[str] = []
    packages = os.environ.get("DBBASIC_PACKAGES_DIR", object_packages.PACKAGES_DIR)
    # Private overlay defaults to a sibling of the active packages dir (same
    # rule as object_server._private_packages_dir), so overriding the packages
    # dir isolates the overlay too.
    private = os.environ.get("DBBASIC_PRIVATE_PACKAGES_DIR") or str(Path(packages).parent / "packages-private")
    if private and Path(private).is_dir():
        roots.append(private)
    roots.append(packages)
    return roots


def _connector_declarations() -> list[dict]:
    """All connector declarations across roots, deduped by collection with the
    private overlay winning (first root wins)."""
    decls: list[dict] = []
    seen: set[str] = set()
    for root in _connector_package_roots():
        for decl in object_packages.iter_connectors(root=root):
            if decl["collection"] in seen:
                continue
            seen.add(decl["collection"])
            decls.append(decl)
    return decls


def process_connectors(*, base_dir: Path | str = "data") -> dict | None:
    """03 external connectors: reconcile each declared collection against its
    outside system.

    For every collection a package declares a connector for, selects the rows
    whose desired state the external world doesn't match yet (pending /
    pending_delete, backoff due), calls the connector's `reconcile(record)`, and
    writes the outcome back via object_connectors.plan_sync -- synced/deleted on
    success, retry-with-backoff on a transient error, dead on a permanent one or
    exhausted attempts. The driver owns the lifecycle; the connector only
    reports ok/error/permanent. Per-row try/except isolates one bad row, and
    per-collection isolation keeps one bad connector from stopping the rest.

    Returns None when disabled or nothing declares a connector; else a summary.
    """
    if not object_connectors.connectors_pass_enabled(base_dir=base_dir):
        return None
    decls = _connector_declarations()
    if not decls:
        return None

    config = object_connectors.connector_config_from_env()
    now = datetime.now(timezone.utc)
    reconciled = synced = dead = skipped = 0

    for decl in decls:
        try:
            records = object_records.read_collection_records(decl["collection"], base_dir=base_dir)
        except (object_collections.CollectionNotFoundError,
                object_collections.InvalidCollectionNameError, OSError, ValueError):
            continue  # collection not installed here -> nothing to reconcile
        due = [r for r in records if object_connectors.is_due(r, now)]
        if not due:
            continue
        due.sort(key=lambda r: (str(r.get("sync_next_at") or ""), str(r.get("created_at") or "")))
        try:
            reconcile = object_connectors.load_connector(decl["module"], decl["entry"])
        except object_connectors.ConnectorLoadError as exc:
            log(f"Connector: {decl['package_id']}/{decl['collection']} not loaded: {exc}", "ERROR")
            continue

        for record in due[:config.batch_size]:
            try:
                outcome = reconcile(record, base_dir=base_dir)
                if not isinstance(outcome, dict):
                    outcome = {"ok": False, "error": f"connector returned {type(outcome).__name__}, expected dict"}
            except Exception as exc:  # noqa: BLE001 -- transient by default; isolate one bad row
                outcome = {"ok": False, "error": str(exc)}
            if outcome.get("skip"):
                # The connector declined this tick (e.g. unconfigured): leave the
                # row exactly as-is -- not an attempt, not a failure, so it waits
                # inspectably instead of backing off toward `dead`. Mirrors the
                # outbox's "unconfigured = queue only" posture.
                skipped += 1
                continue
            update = object_connectors.plan_sync(record, outcome, config, now=now)
            try:
                object_records.update_collection_record(
                    decl["collection"], record["id"], update,
                    base_dir=base_dir, actor=object_connectors.DEFAULT_ACTOR,
                    preserve_read_only=True,
                )
            except Exception as exc:  # noqa: BLE001
                log(f"Connector: {decl['collection']} {record.get('id')} status write failed: {exc}", "ERROR")
                continue
            reconciled += 1
            status = update.get(object_connectors.SYNC_STATUS_FIELD)
            if status in (object_connectors.STATUS_SYNCED, object_connectors.STATUS_DELETED):
                synced += 1
            elif status == object_connectors.STATUS_DEAD:
                dead += 1

    if reconciled:
        log(f"Connectors: reconciled {reconciled} ({synced} synced, {dead} dead)")
    return {"reconciled": reconciled, "synced": synced, "dead": dead, "skipped": skipped}


# --- Main ---

def _may_react(base_dir, *, row_state: bool = False) -> bool:
    """Before each reaction pass: is this box still the primary (a person
    may have fenced it while the last pass ran), and, for mail, connectors
    and timed transitions, has a promotion's hold been released?"""
    import object_replication

    return object_replication.may_react(base_dir, row_state=row_state)


def _primary_passes(base_dir, runtime, loop: "DaemonLoop") -> float:
    """Every pass, in order: a primary, or a box with replication off. This
    is the loop body main() ran before followers existed, moved here
    unchanged so a test can pin it (tests/test_replication_daemon.py).
    Returns the moment main() sleeps from, as before."""
    if runtime is not None:
        if _may_react(base_dir):
            try:
                process_scheduler(runtime)
            except Exception as e:
                log(f"Scheduler error: {e}", 'ERROR')

        if _may_react(base_dir):
            try:
                process_queue(runtime)
            except Exception as e:
                log(f"Queue error: {e}", 'ERROR')

        if _may_react(base_dir):
            try:
                process_events(runtime)
            except Exception as e:
                log(f"Events error: {e}", 'ERROR')

    try:
        cleanup_ratelimit(base_dir=base_dir)
    except Exception as e:
        log(f"Cleanup error: {e}", 'ERROR')

    try:
        process_compactions(base_dir=base_dir)
    except Exception as e:
        log(f"Compaction error: {e}", 'ERROR')

    try:
        process_replication_prune(base_dir=base_dir)
    except Exception as e:
        log(f"Replication prune error: {e}", 'ERROR')

    if _may_react(base_dir, row_state=True):
        try:
            process_stale_transitions(base_dir=base_dir)
        except Exception as e:
            log(f"Auto-transition error: {e}", 'ERROR')
    elif _may_react(base_dir):
        # Held by a promotion: keep its attention item (no-op once there).
        import object_replication

        object_replication.sync_held_attention(base_dir)

    try:
        process_rollups(base_dir=base_dir)
    except Exception as e:
        log(f"Rollup error: {e}", 'ERROR')

    try:
        process_materializations(base_dir=base_dir)
    except Exception as e:
        log(f"Materialize error: {e}", 'ERROR')

    if _may_react(base_dir):
        try:
            process_notifications(base_dir=base_dir)
        except Exception as e:
            log(f"Notify error: {e}", 'ERROR')

    if _may_react(base_dir):
        try:
            object_change_dispatch.dispatch_pending(base_dir=base_dir)
        except Exception as e:
            log(f"Change dispatch error: {e}", 'ERROR')

    if _may_react(base_dir, row_state=True):
        try:
            process_email_outbox(base_dir=base_dir)
        except Exception as e:
            log(f"Email error: {e}", 'ERROR')

    if _may_react(base_dir, row_state=True):
        try:
            process_connectors(base_dir=base_dir)
        except Exception as e:
            log(f"Connectors error: {e}", 'ERROR')

    try:
        process_analytics_retention(base_dir=base_dir)
    except Exception as e:
        log(f"Analytics retention error: {e}", 'ERROR')

    try:
        process_change_log_retention(base_dir=base_dir)
    except Exception as e:
        log(f"Change log retention error: {e}", 'ERROR')

    try:
        process_restore_point_retention(base_dir=base_dir)
    except Exception as e:
        log(f"Restore point retention error: {e}", 'ERROR')

    try:
        process_scheduled_backup(base_dir=base_dir)
    except Exception as e:
        log(f"Scheduled backup error: {e}", 'ERROR')

    try:
        process_attention(base_dir=base_dir)
    except Exception as e:
        log(f"Attention error: {e}", 'ERROR')

    now = time.time()
    if now - loop.last_event_cleanup >= EVENT_CLEANUP_INTERVAL_SECONDS:
        loop.last_event_cleanup = now
        try:
            cleanup_events(base_dir=base_dir)
        except Exception as e:
            log(f"Event cleanup error: {e}", 'ERROR')
    return now


# --- a follower box (object_replication, replication plan phase 5) ----------------------
#
# On a follower the daemon runs: the heartbeat, the pull pass, the digest
# pass and cleanup_ratelimit (plus sync_attention, the divergence's third
# record). Every other pass is skipped: the scheduler, the queue, events,
# change dispatch, auto-transitions, rollups, materializations,
# notifications, mail, connectors, compaction, the journal prune, the
# retention passes, scheduled backups and the attention providers. Their
# work is the primary's, and its results arrive as entries; run here too,
# each would happen twice (a second email, a second handler, a rollup
# written over a followed collection), or be refused as a follower write.
# The boot banner and GET /daemon/status say "follower: reactions off".

REPLICATION_DIGEST_INTERVAL_ENV = "DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS"
_DEFAULT_REPLICATION_DIGEST_INTERVAL = 300
# Pages per pull_once call. The pull pass calls again while the primary says
# there is more, beating the heartbeat between calls, up to
# FOLLOWER_PULL_CALLS per pass so the other passes still run while a
# follower catches up on a long journal.
FOLLOWER_PULL_PAGES = 20
FOLLOWER_PULL_CALLS = 50

FOLLOWER_PASSES = ("_beat", "process_follower_pull", "process_follower_digest",
                   "cleanup_ratelimit", "sync_attention")


class DaemonLoop:
    """What one daemon process remembers between passes."""

    def __init__(self) -> None:
        self.last_event_cleanup = 0.0
        self.last_digest = 0.0
        # Entries were stored since the last digest: the next idle pull
        # (caught up, nothing new) runs the digest pass.
        self.digest_after_catch_up = False
        self.last_pull_state: str | None = None
        # Why the daemon is held (object_replication.daemon_mode), once logged.
        self.held: str | None = None
        # The peer probe (a primary with DBBASIC_REPLICATION_PEERS): due at once.
        self.last_probe = float("-inf")
        self.unfenceable: str | None = None  # the warning last printed (process_peer_probe)


def follower_banner(primary: str) -> str:
    return (f"Follower: reactions off -- following {primary}; this daemon runs only its "
            f"heartbeat, the pull, the digest pass (every {_digest_interval()}s and when idle "
            "after catching up) and the rate-limit cleanup")


# The mail, connector and timed-transition passes: the three a promotion
# holds (see _primary_passes; they are the row_state=True ones). Held is one
# flag on the promoted box, not a queue of items, so what can be counted
# honestly is the passes waiting, not the messages behind them.
HELD_REACTION_PASSES = ("mail", "connectors", "timed transitions")


def held_reactions_banner(base_dir) -> str:
    """The boot-banner line on held reactions: how many passes a promotion
    holds and where to see and release them, or that none are held. Never
    raises: a state file it cannot read is said, not guessed at."""
    try:
        state = object_replication_journal.read_state(base_dir) or {}
        held = (state.get("role") == object_replication_journal.ROLE_PRIMARY
                and object_replication_journal.row_reactions_held(state))
    except Exception as exc:  # noqa: BLE001 -- a banner line never stops the daemon
        return f"Held reactions: replication state unreadable ({exc})"
    if not held:
        return "Held reactions: none"
    return (f"Held reactions: {len(HELD_REACTION_PASSES)} passes held after promotion to epoch "
            f"{state.get('epoch')} ({', '.join(HELD_REACTION_PASSES)}); see GET /admin/replication "
            "or the attention item, then run `python -m object_replication release-reactions "
            "--base-dir <data dir> --set-aside-checked`")


def _digest_interval() -> int:
    return max(1, _env_int(REPLICATION_DIGEST_INTERVAL_ENV, _DEFAULT_REPLICATION_DIGEST_INTERVAL))


def _follower_settings_or_exit(base_dir):
    """object_replication.follower_settings for this box at start, or None
    (not a follower). A follower setting that is wrong stops the daemon,
    named, as journal.settings does."""
    import object_replication

    try:
        settings = object_replication.follower_settings()
        conflict = object_replication.role_conflict(base_dir)
    except object_replication_journal.ReplicationConfigError as exc:
        print(f"Refusing to start: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except object_replication_journal.ReplicationError as exc:
        print(f"Refusing to start: replication/state.json cannot be read or written ({exc})",
              file=sys.stderr)
        raise SystemExit(2)
    if conflict is not None:
        # The environment and state.json disagree about what this box is.
        # Either way round, running would be wrong: fail closed, named.
        print(f"Refusing to start: {conflict}", file=sys.stderr)
        raise SystemExit(2)
    return settings


def run_passes(base_dir, runtime, loop: DaemonLoop, *, follower: bool | None = None) -> float:
    """One poll: the heartbeat, then a follower's passes or every pass.
    Returns the moment the passes ended (main sleeps from it).

    ``follower`` is what the environment says (DBBASIC_FOLLOWER_OF; read
    when None). replication/state.json is read too, every poll (one stat):
    when the two disagree (state.json says follower or fenced and the
    environment does not, or the other way round) the daemon is HELD -- the
    heartbeat and the rate-limit cleanup only, no reaction and no pull --
    and says why once. So a box that becomes a follower while this runs
    stops reacting at the next poll (object_replication.daemon_mode)."""
    import object_replication

    mode, why = object_replication.daemon_mode(base_dir, follower_env=follower)
    _beat(base_dir)
    if mode == object_replication.MODE_PRIMARY and process_peer_probe(base_dir=base_dir, loop=loop):
        # Fenced by a peer's higher epoch just now: not one reaction more.
        mode, why = object_replication.daemon_mode(base_dir, follower_env=follower)
    if mode == object_replication.MODE_PRIMARY:
        loop.held = None
        return _primary_passes(base_dir, runtime, loop)
    if mode == object_replication.MODE_HELD:
        if loop.held != why:
            log(f"Replication: no reaction and no pull runs here: {why}", 'ERROR')
            loop.held = why
        try:
            _fenced_upkeep(base_dir)
        except Exception as e:
            log(f"Replication fenced upkeep error: {e}", 'ERROR')
        try:
            cleanup_ratelimit(base_dir=base_dir)
        except Exception as e:
            log(f"Cleanup error: {e}", 'ERROR')
        return time.time()
    loop.held = None
    try:
        pulled = process_follower_pull(base_dir=base_dir, loop=loop)
    except Exception as e:
        log(f"Replication pull error: {e}", 'ERROR')
        pulled = []
    try:
        process_follower_digest(base_dir=base_dir, loop=loop, pulled=pulled)
    except Exception as e:
        log(f"Replication digest error: {e}", 'ERROR')
    try:
        cleanup_ratelimit(base_dir=base_dir)
    except Exception as e:
        log(f"Cleanup error: {e}", 'ERROR')
    try:
        sync_attention(base_dir=base_dir)
    except Exception as e:
        log(f"Replication attention error: {e}", 'ERROR')
    return time.time()


def process_peer_probe(*, base_dir: Path | str = "data", loop: DaemonLoop | None = None,
                       now: float | None = None) -> bool:
    """On a primary with DBBASIC_REPLICATION_PEERS: every
    DBBASIC_REPLICATION_PROBE_SECONDS (default 15; at once on the first
    poll, before any reaction runs) ask each peer whether it is the primary
    of a higher epoch (object_replication.probe_peers), which fences this
    box if so. True when this probe fenced it. Never raises.

    With or without peers, a primary with followers that nothing can fence
    (no peers, or a probe that cannot run) says so: an attention item, an
    ops event and, each time the warning changes, a banner on stderr."""
    import object_replication

    try:
        settings = object_replication.peer_settings()
    except Exception as e:  # noqa: BLE001
        log(f"Replication peer probe: {e}", 'ERROR')
        return False
    moment = time.time() if now is None else now
    if loop is not None:
        interval = (settings.interval if settings is not None
                    else object_replication.PROBE_INTERVAL_DEFAULT)
        if moment - loop.last_probe < interval:
            return False
        loop.last_probe = moment
    fenced = False
    if settings is not None:
        try:
            result = object_replication.probe_peers(base_dir)
        except Exception as e:  # noqa: BLE001 - a failed probe is the partition case
            log(f"Replication peer probe failed: {e}", 'WARN')
            result = {}
        if result.get("fenced"):
            fenced_by = result.get("fenced_by") or {}
            log(f"Replication: FENCED by {fenced_by.get('primary')} (epoch "
                f"{fenced_by.get('epoch')}); this box takes no writes and runs no reaction "
                "from now on", 'ERROR')
            fenced = True
    warning = object_replication.sync_no_peers_attention(base_dir, log=True)
    if loop is not None and warning != loop.unfenceable:
        if warning is not None:
            print(f"[dbbasic-daemon] {'!' * 72}\n[dbbasic-daemon] replication WARNING: "
                  f"{warning}\n[dbbasic-daemon] {'!' * 72}", file=sys.stderr)
            log(f"Replication: {warning}", 'WARN')
        elif loop.unfenceable is not None:
            log("Replication: the warning that nothing can fence this primary has cleared",
                'INFO')
        loop.unfenceable = warning
    return fenced


def _fenced_upkeep(base_dir) -> None:
    """While held on a fenced box: finish a set-aside a crash left part way,
    and keep its attention item. Both are no-ops once done."""
    import object_replication

    if object_replication.stored_role(base_dir) != object_replication_journal.ROLE_FENCED:
        return
    object_replication.complete_set_aside(base_dir)
    object_replication.sync_fenced_attention(base_dir)
    object_replication.sync_held_attention(base_dir)  # the fence ended any hold


def process_follower_pull(*, base_dir: Path | str = "data", loop: DaemonLoop | None = None,
                          transport=None, now: float | None = None) -> list[dict]:
    """The pull pass: object_replication.pull_once, which honours
    follower.json's backoff (next_attempt_at) and does nothing while the
    pull is stopped; called again at once while it says ``more`` (the
    primary's has_more outlasted its pages), up to FOLLOWER_PULL_CALLS.
    Logs what was stored and each change of state, not every quiet pass.
    Returns each call's summary."""
    import object_replication

    summaries: list[dict] = []
    for _call in range(FOLLOWER_PULL_CALLS):
        summary = object_replication.pull_once(base_dir, transport=transport, now=now,
                                               max_pages=FOLLOWER_PULL_PAGES)
        summaries.append(summary)
        if not summary.get("more") or not _running:
            break
        _beat(base_dir)
    applied = sum(int(s.get("applied") or 0) for s in summaries)
    last = summaries[-1]
    if applied or any(s.get("reseeded") for s in summaries):
        log(f"Replication: stored {applied} entr{'y' if applied == 1 else 'ies'}"
            + (" after a reseed" if any(s.get("reseeded") for s in summaries) else "")
            + f"; at seq {last.get('seq')}")
    state = last.get("state")
    if loop is not None and state and state != loop.last_pull_state and not last.get("waited"):
        if loop.last_pull_state is not None or state != object_replication.STATE_OK:
            detail = object_replication.follower_status(base_dir).get("last_error")
            log(f"Replication: follower {state}" + (f" ({detail})" if detail else ""),
                'INFO' if state == object_replication.STATE_OK else 'WARN')
        loop.last_pull_state = state
    return summaries


def process_follower_digest(*, base_dir: Path | str = "data", loop: DaemonLoop,
                            pulled: list[dict] | None = None, transport=None,
                            now: float | None = None) -> dict | None:
    """The digest pass (object_replication.digest_once): every
    DBBASIC_REPLICATION_DIGEST_INTERVAL_SECONDS (default 300), and when
    idle after catching up -- a pull stored entries, and a later one found
    nothing new -- at most once per interval or 30 s, whichever is shorter.
    Only while the follower is ok. Returns digest_once's answer, or None
    when it was not due."""
    import object_replication

    moment = time.time() if now is None else now
    pulled = pulled or []
    if any(s.get("applied") or s.get("reseeded") for s in pulled):
        loop.digest_after_catch_up = True
    last = pulled[-1] if pulled else None
    idle = (last is not None and last.get("state") == object_replication.STATE_OK
            and not last.get("applied") and not last.get("more")
            and not last.get("waited") and not last.get("busy"))
    interval = _digest_interval()
    since = moment - loop.last_digest
    due = since >= interval or (loop.digest_after_catch_up and idle
                                and since >= min(interval, 30))
    if not due:
        return None
    state = object_replication.read_follower_state(base_dir) or {}
    if state.get("state") != object_replication.STATE_OK:
        return None
    loop.last_digest = moment
    result = object_replication.digest_once(base_dir, transport=transport, now=moment)
    if result.get("busy"):
        loop.last_digest = 0.0
        return result
    # A pass that compared nothing (every stream skipped, or no digest to
    # be had) is not a digest: the next idle pass tries again (at most every
    # 30 s), rather than the next timer in five minutes.
    loop.digest_after_catch_up = not (result.get("compared") or result.get("diverged"))
    if result.get("diverged"):
        divergence = result["diverged"]
        log(f"Replication: the digest of {divergence.get('stream')} differs from the "
            "primary's; the follower is stopped until a reseed is asked for", 'ERROR')
    elif result.get("error"):
        log(f"Replication digest: {result['error']}", 'WARN')
    return result


def sync_attention(*, base_dir: Path | str = "data") -> str | None:
    """object_replication.sync_attention: one attention item while the
    follower is stopped by a divergence, none otherwise."""
    import object_replication

    outcome = object_replication.sync_attention(base_dir)
    if outcome:
        log(f"Replication: attention item {outcome}")
    return outcome


def shutdown(signum, frame):
    global _running
    log("Shutting down...")
    _running = False


def main():
    import argparse

    parser = argparse.ArgumentParser(description="Object Primitive Daemon")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="Poll interval in seconds (default: 1.0)")
    args = parser.parse_args()

    # The primitive-runtime passes (scheduler/queue/events trigger objects)
    # need the optional dbbasic_object_core runtime. The storage passes
    # (compaction, auto-transitions, cleanups) are stdlib and must run
    # regardless -- a deployment without the runtime still gets them.
    try:
        from dbbasic_object_core.runtime.object_runtime import ObjectRuntime
    except ImportError:
        ObjectRuntime = None
    # Native fallback: the repo's own runtime serves the scheduler/queue/
    # events passes (load_object + state_manager + execute_object are the
    # whole surface they use). The legacy dbbasic_object_core runtime keeps
    # precedence where it is installed; deployments without it -- the
    # droplet -- get working scheduled tasks instead of a silent disable
    # (found 2026-07-24: system_invoice_aging/fin_recurring had NO working
    # schedule path in production because this import was missing).
    if ObjectRuntime is None:
        try:
            from python_object_runtime import PythonObjectRuntime as _NativeRuntime
        except ImportError:
            _NativeRuntime = None
    else:
        _NativeRuntime = None

    # Same data-dir resolution as the server: env first, ./data fallback.
    base_dir = os.environ.get("DBBASIC_DATA_DIR", "data")

    # File locks on a network filesystem are unreliable (object_data_dir_fs):
    # with replication on that refuses to start, as the server does.
    try:
        _fs = object_data_dir_fs.check(base_dir, replication=object_replication_journal.enabled())
    except Exception as _exc:  # noqa: BLE001 - the probe is advisory unless it finds one
        _fs = None
        print(f"Data directory filesystem: check failed ({_exc})")
    if _fs is not None and _fs.action == object_data_dir_fs.ACTION_REFUSE:
        print(_fs.message, file=sys.stderr)
        raise SystemExit(2)
    if _fs is not None and _fs.action == object_data_dir_fs.ACTION_WARN:
        print(_fs.message, file=sys.stderr)
    # One parser for every replication setting, shared with the server and
    # the command-line tools: an invalid value stops the daemon, named.
    try:
        _replication = object_replication_journal.settings()
    except object_replication_journal.ReplicationConfigError as _exc:
        print(f"Refusing to start: {_exc}", file=sys.stderr)
        raise SystemExit(2)

    follower = _follower_settings_or_exit(base_dir)

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    print("=" * 60)
    print("Object Primitive Daemon")
    print("=" * 60)
    print(f"Poll interval: {args.interval}s")
    print(f"Data dir: {base_dir}")
    print(f"Object roots: {', '.join(str(root) for root in _object_roots())}")
    if ObjectRuntime is None and _NativeRuntime is None:
        print("Object runtime: NOT installed (scheduler/queue/events passes disabled)")
    else:
        _runtime_label = "dbbasic_object_core" if ObjectRuntime is not None else "native (python_object_runtime)"
        print(f"Object runtime: {_runtime_label}")
        print(f"Scheduler: {'enabled' if _find_trigger_file('scheduler') else 'no scheduler object'}")
        print(f"Queue: {'enabled' if _find_trigger_file('queue') else 'no queue object'}")
        print(f"Events: {'enabled' if _find_trigger_file('events') else 'no events object'}")
    try:
        import object_sandbox

        print(f"User objects: {object_sandbox._verdict(object_sandbox.isolation_status())}")
    except Exception as exc:  # noqa: BLE001 -- a banner line never stops the daemon
        print(f"User objects: status unavailable ({exc})")
    print(f"Croniter: {'available' if croniter else 'NOT installed (cron tasks cannot run; pip install -e .[scheduler])'}")
    print(f"Rate limit cleanup: {'enabled' if (Path(base_dir) / 'ratelimit').exists() else 'no ratelimit dir yet'}")
    if _replication.enabled:
        print(f"Replication journal: prune on a primary every "
              f"{_replication.prune_interval_seconds}s, bound {_replication.max_bytes} bytes, "
              f"collections {', '.join(sorted(_replication.collections))}")
        for _warning in object_replication_journal.settings_warnings(base_dir, roots=_object_roots()):
            print(f"Replication WARNING: {_warning}", file=sys.stderr)
    if follower is not None:
        print(follower_banner(follower.primary))
    print(f"Compaction interval: {_env_int(COMPACTION_INTERVAL_SECONDS_ENV, _DEFAULT_COMPACTION_INTERVAL_SECONDS)}s")
    _startup_rules = auto_transition_rules_from_env()
    print(
        f"Auto-transition rules: {len(_startup_rules)} configured "
        f"(interval {_env_int(AUTO_TRANSITION_INTERVAL_SECONDS_ENV, _DEFAULT_AUTO_TRANSITION_INTERVAL_SECONDS)}s)"
    )
    print(f"Rollups: {'enabled' if object_rollups.rollup_pass_enabled(base_dir=base_dir) else 'disabled (rollup_enabled flag off)'}")
    print(
        f"Materialize: {'enabled' if object_materialize.materialize_pass_enabled(base_dir=base_dir) else 'disabled (materialize_enabled flag off)'} "
        f"(interval {_env_int(MATERIALIZE_INTERVAL_SECONDS_ENV, _DEFAULT_MATERIALIZE_INTERVAL_SECONDS)}s)"
    )
    print(f"Notify: {'enabled' if object_notify.notify_pass_enabled(base_dir=base_dir) else 'disabled (notify_enabled flag off)'} (every poll)")
    print(f"Change dispatch: {'enabled' if object_change_dispatch.change_dispatch_enabled(base_dir=base_dir) else 'disabled (DBBASIC_ENABLE_CHANGE_DISPATCH unset)'}")
    print(held_reactions_banner(base_dir))
    _clp = object_record_changes.retention_policy()
    if _clp["days"] or _clp["max_entries"]:
        _bounds = " and ".join(
            part for part in (
                f"{_clp['days']}d" if _clp["days"] else "",
                f"{_clp['max_entries']} entries" if _clp["max_entries"] else "",
            ) if part)
        _fate = "archived" if _clp["archive"] else "DELETED"
        _keep = ("all archives kept" if not _clp["keep_archives"]
                 else f"newest {_clp['keep_archives']} archives kept")
        print(f"Change logs: keep {_bounds}; older entries {_fate} ({_keep})")
    else:
        print("Change logs: unbounded (set DBBASIC_CHANGE_LOG_RETENTION_DAYS "
              "or DBBASIC_CHANGE_LOG_MAX_ENTRIES)")
    # Books readiness is advisory, never a gate -- the composers are
    # deliberately soft dependencies. But a composer that skips because its
    # accounts are unmapped otherwise says so only in a return value nobody
    # reads, which is harmless on a demo box and a data-integrity hole the
    # day real books arrive. Say it out loud at boot instead.
    try:
        _books = object_books_status.books_status(base_dir=base_dir)
        if _books["ready"]:
            print("Books: ready (every installed composer can post)")
        else:
            print(f"Books: NOT READY -- {_books['summary']}")
            for _problem in _books.get("problems", [])[:6]:
                print(f"  - {_problem.get('id')}: {_problem.get('impact')}")
    except Exception as _exc:  # never let a status check stop the daemon
        print(f"Books: status unavailable ({_exc})")
    # Same posture for reactions: packages that declare handlers or
    # schedules which cannot run here are named at boot, not discovered
    # weeks later as invoices that never flipped to paid.
    try:
        _reactions = object_daemon_status.reactions_status(base_dir=base_dir)
        if follower is not None:
            print(f"Reactions: {object_daemon_status.FOLLOWER_REACTIONS_OFF} (they run on the "
                  "primary; their results arrive as entries)")
        elif not _reactions["problems"]:
            print("Reactions: every installed handler and schedule can run")
        else:
            print("Reactions: NOT ALL RUNNING")
            for _problem in _reactions["problems"]:
                if _problem["id"] == "daemon_not_running":
                    continue  # this process IS the daemon
                print(f"  - {_problem['id']}: {_problem['impact']} -- {_problem['fix']}")
    except Exception as _exc:
        print(f"Reactions: status unavailable ({_exc})")
    _smtp_config = object_email.smtp_config_from_env()
    if not object_email.email_pass_enabled(base_dir=base_dir):
        _email_state = "disabled (email_enabled flag off)"
    elif not _smtp_config.configured:
        _email_state = f"queuing only (DBBASIC_SMTP_MODE={_smtp_config.mode!r}, not configured)"
    else:
        _email_state = f"enabled (mode={_smtp_config.mode})"
    print(f"Email: {_email_state}")
    _connector_decls = _connector_declarations()
    if not object_connectors.connectors_pass_enabled(base_dir=base_dir):
        _connectors_state = "disabled (connectors_enabled flag off)"
    elif not _connector_decls:
        _connectors_state = "no connectors declared"
    else:
        _connectors_state = f"{len(_connector_decls)} connector(s): " + ", ".join(
            f"{d['package_id']}/{d['collection']}" for d in _connector_decls)
    print(f"Connectors: {_connectors_state}")
    try:
        _attention_sources = object_records.read_collection_records(
            ATTENTION_SOURCES_COLLECTION, base_dir=base_dir)
    except Exception:
        _attention_sources = None
    if _attention_sources is None:
        _attention_state = "no attention_sources collection (app-nav not installed)"
    elif not _attention_sources:
        _attention_state = "no queues declared"
    else:
        _attention_state = (
            f"{len(_attention_sources)} queue(s) "
            f"(interval {_env_int(ATTENTION_INTERVAL_ENV, _DEFAULT_ATTENTION_INTERVAL)}s)")
    print(f"Attention: {_attention_state}")
    if object_analytics.analytics_enabled():
        print(f"Analytics: capture ON (retention {object_analytics.retention_days()}d)")
    else:
        print("Analytics: capture off (DBBASIC_ANALYTICS unset)")
    # Stated in words, every boot, because the cookie is the only thing
    # this server stores on somebody else's device and the setting that
    # turns it on is one word in an env file. An operator should not have
    # to go and read a document to find out what they took on.
    print(f"Analytics: {object_analytics.visitor_cookie_posture()}")
    try:
        _backups = object_backup_schedule.status(base_dir)
        print(f"Backups: {object_backup_schedule.summary_line(_backups)}")
        if _backups.get("enabled"):
            print(f"  destination: {_backups.get('destination')}")
        for _warning in _backups.get("warnings") or []:
            print(f"  - warning: {_warning}")
    except Exception as _exc:  # a banner line never stops the daemon
        print(f"Backups: status unavailable ({_exc})")
    print()
    print("Press Ctrl+C to stop")
    print("=" * 60)
    print()

    if ObjectRuntime is not None:
        runtime = ObjectRuntime(base_dir=str(base_dir))
    elif _NativeRuntime is not None:
        runtime = _NativeRuntime()
    else:
        runtime = None
    loop = DaemonLoop()

    while _running:
        now = run_passes(base_dir, runtime, loop, follower=follower is not None)

        # Sleep in small increments for responsive shutdown
        deadline = now + args.interval
        while _running and time.time() < deadline:
            time.sleep(0.1)

    log("Daemon stopped.")


if __name__ == "__main__":
    main()
