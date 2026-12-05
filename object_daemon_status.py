"""Read-only status summaries for the DBBASIC daemon primitives.

The daemon owns delivery and scheduling. This module only reads the same TSV
state so Scroll and admin dashboards can see what is due, pending, failing, and
retained without executing objects.
"""

from __future__ import annotations

import importlib.util
import json
import time
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import object_change_dispatch
import object_events
import object_handlers
import object_state
from object_namespace import find_trigger_file, get_object_roots
from object_versions import DEFAULT_DATA_DIR

# The daemon touches this file in the data dir on every poll loop
# (object_daemon._beat), throttled to once per DAEMON_HEARTBEAT_EVERY
# seconds. It is one small file, overwritten, never appended -- bounded by
# construction. Its only reader is reactions_status below: "is any daemon
# actually running against this data dir?" had no answer before, so a box
# with a dozen scheduled passes and no daemon looked exactly like a quiet one.
DAEMON_HEARTBEAT_NAME = ".daemon_heartbeat"
DAEMON_HEARTBEAT_EVERY = 30
# A heartbeat older than this means no daemon is running here now.
DAEMON_STALE_AFTER_SECONDS = 600
# What the boot banner and GET /daemon/status say on a follower box, whose
# daemon runs only the heartbeat, the pull, the digest pass and the
# rate-limit cleanup (object_daemon.run_passes).
FOLLOWER_REACTIONS_OFF = "follower: reactions off"


def daemon_status(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    object_roots: Iterable[Path | str] | None = None,
    rate_limit_dir: Path | str | None = None,
    event_keep_count: int | None = object_events.DEFAULT_EVENT_KEEP_COUNT,
    event_keep_seconds: int | None = object_events.DEFAULT_EVENT_KEEP_SECONDS,
    now: int | None = None,
) -> dict[str, Any]:
    """Return a read-only scheduler/queue/event summary for operators."""
    data_dir = Path(base_dir)
    roots = [Path(root) for root in (object_roots if object_roots is not None else get_object_roots())]
    current_time = int(time.time() if now is None else now)

    scheduler_source = find_trigger_file("scheduler", roots) is not None
    queue_source = find_trigger_file("queue", roots) is not None
    events_source = find_trigger_file("events", roots) is not None

    scheduler = _scheduler_status(data_dir, scheduler_source, current_time)
    queue = _queue_status(data_dir, queue_source, current_time)
    events = _events_status(data_dir, events_source)
    cleanup = _cleanup_status(
        rate_limit_dir=rate_limit_dir,
        event_keep_count=event_keep_count,
        event_keep_seconds=event_keep_seconds,
    )

    invalid_rows = (
        scheduler["tasks"]["invalid"]
        + queue["messages"]["invalid"]
        + events["events"]["invalid"]
        + events["subscriptions"]["invalid"]
    )
    failed_deliveries = events["subscriptions"]["by_delivery_status"].get("failed", 0)

    return {
        "status": "degraded" if invalid_rows or failed_deliveries else "ok",
        "timestamp": _utc_timestamp(current_time),
        "daemon": {
            "mode": "polling",
            "croniter_available": importlib.util.find_spec("croniter") is not None,
            "object_roots": {"count": len(roots)},
            "reactions": reactions_status(base_dir=data_dir, object_roots=roots,
                                          now=current_time),
            "triggers": {
                "scheduler": {"object_id": "scheduler", "source_present": scheduler_source},
                "queue": {"object_id": "queue", "source_present": queue_source},
                "events": {"object_id": object_events.EVENTS_OBJECT_ID, "source_present": events_source},
            },
        },
        "scheduler": scheduler,
        "queue": queue,
        "events": events,
        "cleanup": cleanup,
    }


def reactions_status(
    *,
    base_dir: Path | str = DEFAULT_DATA_DIR,
    object_roots: Iterable[Path | str] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Would the reactions installed packages declare actually run here?

    Read-only, like object_books_status: it changes nothing, it only says
    out loud what used to be silent. Four ways an installed app quietly
    does nothing, each found on a real install:

      handlers_inert        system objects declare HANDLES, but neither
                            DBBASIC_ENABLE_EVENT_HANDLERS nor
                            DBBASIC_ENABLE_CHANGE_DISPATCH is set (the
                            default), so no invoice flips to paid, no
                            journal composes, no stock moves.
      storage_writes_unreacted
                            handlers are on for HTTP writes only; writes an
                            action, runner or webhook makes at storage
                            level reach no handler without change dispatch.
      cron_needs_croniter   active cron schedules exist and croniter is not
                            installed, so the daemon can never compute a
                            next run for them.
      daemon_not_running    there is daemon work (active schedules, or the
                            change-dispatch replay) and no daemon heartbeat
                            in this data dir, or only a stale one.

    Problems are reported only when something is installed that they
    affect -- a box with no handlers and no schedules has nothing to say.
    The flags' defaults are NOT changed here; turning reactions on is an
    operator decision (see docs/single-vm-deployment.md).
    """
    data_dir = Path(base_dir)
    current = int(time.time() if now is None else now)
    roots = None if object_roots is None else [Path(root) for root in object_roots]

    try:
        index = object_handlers.build_index(roots)
    except Exception:  # a status read must never raise
        index = {}
    handler_ids = sorted({object_id for ids in index.values() for object_id in ids})
    http_on = object_handlers.handlers_enabled()
    replay_on = object_change_dispatch.change_dispatch_enabled(base_dir=data_dir)

    try:
        tasks, _invalid = _prefixed_json_rows(data_dir, "scheduler", "task_")
    except Exception:
        tasks = []
    active = [t for t in tasks if _status_name(t.get("status")) == "active"]
    cron = [t for t in active if str(t.get("type") or "") == "cron"]
    croniter_available = importlib.util.find_spec("croniter") is not None

    heartbeat = data_dir / DAEMON_HEARTBEAT_NAME
    try:
        last_seen = int(heartbeat.stat().st_mtime)
    except OSError:
        last_seen = None
    daemon_running = last_seen is not None and current - last_seen <= DAEMON_STALE_AFTER_SECONDS

    problems: list[dict[str, str]] = []
    if handler_ids and not http_on and not replay_on:
        problems.append({
            "id": "handlers_inert", "severity": "error",
            "impact": (f"{len(handler_ids)} installed handler object(s) declare HANDLES "
                       f"({_names(handler_ids)}) and none of them runs: "
                       f"{object_handlers.HANDLERS_ENABLED_ENV} and "
                       f"{object_change_dispatch.ENABLE_ENV} are both unset"),
            "fix": (f"set {object_change_dispatch.ENABLE_ENV}=true (and run the daemon) "
                    f"and/or {object_handlers.HANDLERS_ENABLED_ENV}=true"),
        })
    elif handler_ids and http_on and not replay_on:
        problems.append({
            "id": "storage_writes_unreacted", "severity": "warning",
            "impact": ("handlers run for HTTP writes only: writes that actions, "
                       "scheduled runners and webhooks make at storage level reach "
                       f"no handler while {object_change_dispatch.ENABLE_ENV} is unset"),
            "fix": f"set {object_change_dispatch.ENABLE_ENV}=true and run the daemon",
        })
    baseline = object_change_dispatch.first_pass_report(base_dir=data_dir) if replay_on else None
    if baseline and baseline.get("mode") == "from_now" and baseline.get("skipped_total"):
        problems.append({
            "id": "change_dispatch_skipped_history", "severity": "warning",
            "impact": str(baseline.get("message") or ""),
            "fix": (f"if those reactions matter, replay them once with "
                    f"{object_change_dispatch.FROM_ENV}=beginning after removing the "
                    f"dispatch cursor (read docs/logic-decisions.md #9 first)"),
        })
    if cron and not croniter_available:
        problems.append({
            "id": "cron_needs_croniter", "severity": "error",
            "impact": (f"{len(cron)} active cron schedule(s) ({_names(_task_names(cron))}) "
                       "can never run: croniter is not installed, so the daemon "
                       "cannot compute their next run"),
            "fix": "pip install -e '.[scheduler]' (croniter) in the server's virtualenv",
        })
    if (active or replay_on) and not daemon_running:
        work = []
        if active:
            work.append(f"{len(active)} active scheduled task(s)")
        if replay_on:
            work.append("the change-dispatch replay")
        seen = ("no daemon has ever run against this data dir" if last_seen is None
                else f"the daemon was last seen {current - last_seen}s ago")
        problems.append({
            "id": "daemon_not_running", "severity": "error",
            "impact": f"{' and '.join(work)} need the daemon, and {seen}",
            "fix": "run `python object_daemon.py` as a service alongside the server",
        })

    follower = _follower_of()
    if follower is not None:
        # Nothing reacts on a follower, by design: the primary runs every
        # handler and schedule, and their results arrive as entries. So
        # "handlers inert" and the like are not problems here; that nothing
        # pulls is.
        problems = []
        if not daemon_running:
            seen = ("no daemon has ever run against this data dir" if last_seen is None
                    else f"the daemon was last seen {current - last_seen}s ago")
            problems.append({
                "id": "daemon_not_running", "severity": "error",
                "impact": f"this follower's pull needs the daemon, and {seen}",
                "fix": "run `python object_daemon.py` as a service alongside the server",
            })
    answer: dict[str, Any] = {
        "status": "degraded" if any(p["severity"] == "error" for p in problems) else "ok",
        "handlers": {
            "objects": len(handler_ids),
            "event_handlers_enabled": http_on,
            "change_dispatch_enabled": replay_on,
            "change_dispatch_baseline": baseline,
        },
        "schedules": {
            "active": len(active),
            "active_cron": len(cron),
            "croniter_available": croniter_available,
        },
        "daemon": {
            "running": daemon_running,
            "last_seen": _epoch_iso(last_seen),
        },
        "problems": problems,
    }
    if follower is not None:
        # Only on a follower: elsewhere the answer is what it always was.
        answer["follower"] = {"reactions": "off", "message": FOLLOWER_REACTIONS_OFF,
                              "primary": follower}
    return answer


def _follower_of() -> str | None:
    """The primary's URL when this box is a follower (object_replication),
    else None. Never raises: a status read must not."""
    try:
        import object_replication

        return object_replication.primary_url() if object_replication.configured() else None
    except Exception:  # noqa: BLE001
        return None


def _task_names(tasks: Iterable[Mapping[str, Any]]) -> list[str]:
    return sorted(str(t.get("id") or t.get("object_id") or "?") for t in tasks)


def _names(items: list[str], limit: int = 6) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f", and {len(items) - limit} more" if len(items) > limit else "")


def _scheduler_status(base_dir: Path, source_present: bool, now: int) -> dict[str, Any]:
    rows, invalid = _prefixed_json_rows(base_dir, "scheduler", "task_")
    by_status = _status_counts(rows)
    active_rows = [row for row in rows if _status_name(row.get("status")) == "active"]
    next_runs = [_coerce_epoch(row.get("next_run")) for row in active_rows]
    next_runs = [value for value in next_runs if value is not None]
    due_runs = [value for value in next_runs if value <= now]
    future_runs = [value for value in next_runs if value > now]
    earliest = min(next_runs) if next_runs else None

    return {
        "object_id": "scheduler",
        "source_present": source_present,
        "state_present": _state_present(base_dir, "scheduler"),
        "tasks": {
            "total": len(rows) + invalid,
            "valid": len(rows),
            "invalid": invalid,
            "by_status": by_status,
            "active": len(active_rows),
            "due": len(due_runs),
            "future": len(future_runs),
            "missing_next_run": len(active_rows) - len(next_runs),
            "next_run": earliest,
            "next_run_iso": _epoch_iso(earliest),
        },
    }


def _queue_status(base_dir: Path, source_present: bool, now: int) -> dict[str, Any]:
    rows, invalid = _prefixed_json_rows(base_dir, "queue", "msg_")
    by_status = _status_counts(rows)
    pending = [row for row in rows if _status_name(row.get("status")) == "pending"]
    visible = []
    delayed = []
    expired = []

    for row in pending:
        expires_at = _coerce_epoch(row.get("expires_at"))
        visible_after = _coerce_epoch(row.get("visible_after")) or 0
        if expires_at is not None and expires_at < now:
            expired.append(row)
        elif visible_after > now:
            delayed.append((row, visible_after))
        else:
            visible.append(row)

    next_visible = min((visible_after for _row, visible_after in delayed), default=None)

    return {
        "object_id": "queue",
        "source_present": source_present,
        "state_present": _state_present(base_dir, "queue"),
        "messages": {
            "total": len(rows) + invalid,
            "valid": len(rows),
            "invalid": invalid,
            "by_status": by_status,
            "pending_visible": len(visible),
            "pending_delayed": len(delayed),
            "expired_pending": len(expired),
            "next_visible_at": next_visible,
            "next_visible_at_iso": _epoch_iso(next_visible),
        },
    }


def _events_status(base_dir: Path, source_present: bool) -> dict[str, Any]:
    event_rows, invalid_events = _prefixed_json_rows(base_dir, object_events.EVENTS_OBJECT_ID, "event_")
    subscription_rows, invalid_subscriptions = _prefixed_json_rows(
        base_dir,
        object_events.EVENTS_OBJECT_ID,
        "sub_",
    )
    sorted_events = sorted(
        event_rows,
        key=lambda item: (_coerce_epoch(item.get("timestamp")) or 0, str(item.get("id", ""))),
        reverse=True,
    )
    latest = _sanitize_event(sorted_events[0]) if sorted_events else None
    by_event_type = _counts_by_field(event_rows, "event_type")
    by_delivery_status = _delivery_status_counts(subscription_rows)

    return {
        "object_id": object_events.EVENTS_OBJECT_ID,
        "source_present": source_present,
        "state_present": _state_present(base_dir, object_events.EVENTS_OBJECT_ID),
        "events": {
            "total": len(event_rows) + invalid_events,
            "valid": len(event_rows),
            "invalid": invalid_events,
            "by_event_type": by_event_type,
            "latest": latest,
        },
        "subscriptions": {
            "total": len(subscription_rows) + invalid_subscriptions,
            "valid": len(subscription_rows),
            "invalid": invalid_subscriptions,
            "by_event_type": _counts_by_field(subscription_rows, "event_type"),
            "by_delivery_status": by_delivery_status,
            "pending_deliveries": sum(
                _pending_delivery_count(subscription, event_rows)
                for subscription in subscription_rows
            ),
        },
    }


def _cleanup_status(
    *,
    rate_limit_dir: Path | str | None,
    event_keep_count: int | None,
    event_keep_seconds: int | None,
) -> dict[str, Any]:
    return {
        "event_retention": {
            "keep_count": event_keep_count,
            "keep_seconds": event_keep_seconds,
        },
        "rate_limit_files": _rate_limit_file_count(rate_limit_dir),
    }


def _prefixed_json_rows(
    base_dir: Path,
    object_id: str,
    prefix: str,
) -> tuple[list[dict[str, Any]], int]:
    rows: list[dict[str, Any]] = []
    invalid = 0

    for key, value in object_state.get_object_state(object_id, base_dir).items():
        if not key.startswith(prefix):
            continue
        item = _json_mapping(value)
        if item is None:
            invalid += 1
        else:
            rows.append(item)

    return rows, invalid


def _json_mapping(value: Any) -> dict[str, Any] | None:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str):
        return None
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(loaded, Mapping):
        return None
    return dict(loaded)


def _status_counts(rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    return dict(sorted(Counter(_status_name(row.get("status")) for row in rows).items()))


def _counts_by_field(rows: Iterable[Mapping[str, Any]], field: str) -> dict[str, int]:
    return dict(sorted(Counter(_text_or_unknown(row.get(field)) for row in rows).items()))


def _delivery_status_counts(subscriptions: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    counts = Counter()
    for subscription in subscriptions:
        delivery = subscription.get("delivery")
        if isinstance(delivery, Mapping):
            counts[_status_name(delivery.get("status"), default="idle")] += 1
        else:
            counts["idle"] += 1
    return dict(sorted(counts.items()))


def _pending_delivery_count(
    subscription: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
) -> int:
    event_type = subscription.get("event_type")
    matching = [
        event for event in events
        if event.get("event_type") == event_type
    ]
    matching.sort(
        key=lambda item: (_coerce_epoch(item.get("timestamp")) or 0, str(item.get("id", "")))
    )
    if not matching:
        return 0

    last_event_id = subscription.get("last_event_id")
    if not last_event_id:
        return len(matching)

    for index, event in enumerate(matching):
        if event.get("id") == last_event_id:
            return max(0, len(matching) - index - 1)
    return len(matching)


def _sanitize_event(event: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": event.get("id"),
        "event_type": event.get("event_type"),
        "source": event.get("source"),
        "actor": event.get("actor"),
        "timestamp": _coerce_epoch(event.get("timestamp")),
        "created_at": event.get("created_at"),
    }


def _status_name(value: Any, *, default: str = "unknown") -> str:
    if not isinstance(value, str):
        return default
    stripped = value.strip().lower()
    return stripped or default


def _text_or_unknown(value: Any) -> str:
    if not isinstance(value, str):
        return "unknown"
    stripped = value.strip()
    return stripped or "unknown"


def _coerce_epoch(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _epoch_iso(value: int | None) -> str | None:
    if value is None:
        return None
    return _utc_timestamp(value)


def _utc_timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()


def _state_present(base_dir: Path, object_id: str) -> bool:
    return object_state.object_state_file(object_id, base_dir).exists()


def _rate_limit_file_count(rate_limit_dir: Path | str | None) -> int:
    if rate_limit_dir is None:
        return 0
    directory = Path(rate_limit_dir)
    if not directory.exists():
        return 0
    return sum(1 for path in directory.glob("*.txt") if path.is_file())
