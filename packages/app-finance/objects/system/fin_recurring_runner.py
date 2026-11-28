"""Run due fin_recurring templates: the dormant half of adjusting entries.

fin_recurring shipped schema-only (template_lines, frequency, next_run,
auto_post) -- the daemon never processed it. This object is the engine:
POST runs one pass over due templates (is_active, next_run <= today),
composes a journal (kind=adjusting) from template_lines, posts it when
auto_post says so AND it balances (an unbalanced template stays draft with a
note -- a broken template must never crash the pass), then advances
next_run by frequency and stamps last_run.

Time-driven work belongs to the daemon (docs/logic-decisions.md #2): wire it
via the existing scheduler contract -- a scheduler task with
object_id="system_fin_recurring_runner", method="POST" on a daily cron. Also
callable manually (an admin "run now"). Idempotent per period:
generated_from="fin_recurring/{id}:{next_run}".
"""

import json
import os
from datetime import date, timedelta

import object_finance
import object_records

ACTOR = "fin_recurring_runner"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _add_months(current, months):
    """Same day `months` later, clamped to the end of a shorter month (the
    31st of a 30-day month runs on the 30th; Feb 29 in a common year runs on
    the 28th) -- the same clamp billing_runner._advance uses, so a schedule
    never raises on a day the target month lacks."""
    index = current.month - 1 + months
    year, month = current.year + index // 12, index % 12 + 1
    for day in (current.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    return None


def _advance(day_iso, frequency):
    """next_run after `day_iso` for one of the schema's frequency enum values.

    Only weekly/monthly/yearly used to be handled; `daily` and `quarterly`
    fell through to the monthly default (a daily accrual booked once a
    month, a quarterly entry three times a quarter), and `yearly` from Feb
    29 raised ValueError. An unknown frequency answers "" so the caller
    refuses to advance rather than guessing a period."""
    try:
        y, m, d = (int(x) for x in day_iso.split("-"))
        current = date(y, m, d)
    except (ValueError, AttributeError):
        return ""
    freq = (frequency or "monthly").strip().lower()
    if freq == "daily":
        return (current + timedelta(days=1)).isoformat()
    if freq == "weekly":
        return (current + timedelta(days=7)).isoformat()
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}.get(freq)
    if months is None:
        return ""
    advanced = _add_months(current, months)
    return advanced.isoformat() if advanced else ""


def _run_template(base, tpl, today):
    """One due template: compose its period's journal, then advance.

    The period is consumed only once its journal exists (composed now, or by
    an earlier pass that crashed before advancing) or there is definitively
    nothing to book. When compose_posted_journal could not read the books it
    declines to risk a duplicate -- right for the journal, wrong for the
    schedule: advancing then would lose the period for good, so next_run is
    left where it is and the next pass retries it.
    Returns (result-or-None, composed_now)."""
    next_run = (tpl.get("next_run") or "").strip()
    marker = f"fin_recurring/{tpl['id']}:{next_run}"
    already = object_finance.find_journal_by_provenance(base, marker) is not None
    result, composed_now = None, False
    if not already:
        try:
            lines_spec = json.loads(tpl.get("template_lines") or "[]")
        except (ValueError, TypeError):
            return {"template": tpl["id"], "error": "bad template_lines JSON"}, False
        auto_post = (tpl.get("auto_post") or "").lower() in ("true", "1", "yes")
        composed = object_finance.compose_posted_journal(
            base,
            generated_from=marker,
            date=next_run,
            description=f"{tpl.get('name') or 'Recurring entry'} ({next_run})",
            lines=lines_spec,
            owner_id=tpl.get("owner_id", ""),
            entity_id=tpl.get("entity_id", ""),
            kind="adjusting",
            actor=ACTOR,
            post=auto_post,
        )
        if not composed.get("ok"):
            return {"template": tpl["id"], "error": composed.get("error", "compose failed")}, False
        result = {"template": tpl["id"],
                  "journal": composed.get("journal_id", ""),
                  "posted": bool(composed.get("posted"))}
        if "did not balance" in (composed.get("note") or ""):
            result["note"] = "unbalanced: left draft"
        inconclusive = (not composed.get("journal_id")
                        and "unreadable" in str(composed.get("skipped") or ""))
        if inconclusive:
            return result, False
        composed_now = bool(composed.get("journal_id")) and not composed.get("skipped")
    following = _advance(next_run, tpl.get("frequency"))
    if not following:
        error = {"template": tpl["id"],
                 "error": f"cannot advance frequency {tpl.get('frequency')!r} from {next_run}"}
        return (result or error), composed_now
    object_records.update_collection_record(
        "fin_recurring", tpl["id"],
        {"next_run": following, "last_run": next_run},
        base_dir=base, actor=ACTOR,
    )
    return result, composed_now


def POST(request):
    base = _base_dir()
    today = str(request.get("today") or date.today().isoformat())
    try:
        templates = object_records.read_collection_records("fin_recurring", base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "fin_recurring not installed"}

    ran, results = 0, []
    for tpl in templates:
        if (tpl.get("is_active") or "").lower() not in ("true", "1", "yes"):
            continue
        next_run = (tpl.get("next_run") or "").strip()
        if not next_run or next_run > today:
            continue
        # One broken template must not stop the ones after it (a raise here
        # used to abort the pass on every run, so every later template was
        # never composed). Its error is reported and it is retried next pass.
        try:
            result, composed_now = _run_template(base, tpl, today)
        except Exception as exc:  # noqa: BLE001 -- isolate templates
            results.append({"template": tpl.get("id", ""),
                            "error": f"{type(exc).__name__}: {exc}"})
            continue
        if result is not None:
            results.append(result)
        if composed_now:
            ran += 1
    return {"ok": True, "ran": ran, "results": results, "today": today}
