"""system_usage_rollup -- fold events into the buckets rating reads.

POST {today?} -- walks unrated usage_events, puts each in the bucket of
(subscription, metric, the billing period in which it OCCURRED), and writes
or updates the matching usage_summaries row, marking the events rated.

Why a fold at all, when rating could sum events directly: a month of
per-request rows must not be part of every invoice render, and pricing
must not be welded to the write side's shape. With this bucket in
between, metering can start batching later and no pricing code changes
(plan/billing-metering-spec.md section 2).

**Usage is bucketed by when it occurred (decision 4, owner, 2026-11-30).**
It used to land in the subscription's CURRENT period at fold time, so 100
calls made on 29 June and folded after the period rolled over were counted,
and rated against the allowance, in July (finding M11) -- moving overage
between periods and changing what a customer with an allowance pays. Now an
event's occurred_at picks its period: the current one, an earlier period
that already has a summary, or an earlier period counted back from the
current one by the plan's length. Usage is billed in arrears, at the close
of the period it occurred in.

Idempotent by construction rather than by marker. A summary is not
incremented; it is DERIVED: every event, rated or being folded now, belongs
to exactly one bucket by its own date, so a bucket's value is the sum of
its events, and writing that value twice writes the same value. A re-run
after a crash adds nothing twice, and a period that closed in between (its
summary invoiced from events not yet marked) finds the same value and
writes nothing.

**What is not decided, and so is not done.** Usage that arrives after its
period was invoiced (a late event for a closed, billed period) would change
a summary somebody has already been billed from; how to bill it -- against
which allowance, on which invoice -- is not settled. Such events are left
UNRATED and reported (late_for_invoiced_period), visible and unbilled,
rather than silently added to a closed bill or moved into the next period.

Costs are summed alongside quantities, which is what makes margin per
customer per metric a read.
"""

import os
from datetime import date
from decimal import Decimal, InvalidOperation

import object_ids
import object_records

ACTOR = "system_usage_rollup"
_MAX_PERIODS_BACK = 240


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _dec(value):
    try:
        return Decimal(str(value or "0"))
    except InvalidOperation:
        return Decimal(0)


def _int(value):
    try:
        return int(str(value or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


def _truthy(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _retreat(day_iso, period):
    """The same day one period earlier, clamped to the month's end (the
    biller's _advance, run backwards)."""
    try:
        y, m, d = (int(x) for x in str(day_iso)[:10].split("-"))
    except (ValueError, AttributeError):
        return ""
    if period == "year":
        y, months = y - 1, m
    else:
        months = m - 1
        if months < 1:
            y, months = y - 1, 12
    for day in (d, 30, 29, 28):
        try:
            return date(y, months, day).isoformat()
        except ValueError:
            continue
    return ""


def _period_of(sub, period, day, known):
    """(start, end) of the billing period in which `day` falls: the current
    one for anything on or after its start (or undated), else an earlier
    period that already has a summary, else one counted back from the
    current start by the plan's length. Periods are [start, end)."""
    start = str(sub.get("current_period_start") or "")[:10]
    end = str(sub.get("current_period_end") or "")[:10]
    if not day or not start or day >= start:
        return start, end
    for s, e in known:
        if s and e and s <= day < e:
            return s, e
    later = start
    for _ in range(_MAX_PERIODS_BACK):
        earlier = _retreat(later, period)
        if not earlier or earlier >= later:
            break
        if earlier <= day:
            return earlier, later
        later = earlier
    return start, end


def POST(request):
    base = _base_dir()
    today = str(request.get("today") or date.today().isoformat())

    try:
        events = object_records.read_collection_records("usage_events", base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "metering not installed (usage_events absent)"}
    try:
        subs = {s["id"]: s for s in
                object_records.read_collection_records("subscriptions", base_dir=base)}
    except Exception:
        subs = {}
    try:
        plans = {p["id"]: p for p in
                 object_records.read_collection_records("billing_plans", base_dir=base)}
    except Exception:
        plans = {}
    try:
        summaries = object_records.read_collection_records("usage_summaries", base_dir=base)
    except Exception:
        # Could not look. Folding now could create a second bucket for one
        # period; leave the events unrated instead.
        return {"ok": True, "skipped": "usage_summaries unreadable; nothing folded",
                "today": today}

    existing = {(s.get("subscription_id"), s.get("metric"),
                 str(s.get("period_start") or "")[:10],
                 str(s.get("period_end") or "")[:10]): s for s in summaries}
    known = {}
    for sub_id, metric, start, end in existing:
        known.setdefault((sub_id, metric), []).append((start, end))

    def bucket_of(event):
        sub = subs.get(event.get("subscription_id"))
        if sub is None:
            return None
        metric = str(event.get("metric") or "")
        plan = plans.get(sub.get("plan_id")) or {}
        start, end = _period_of(sub, str(plan.get("period") or "month"),
                                str(event.get("occurred_at") or "")[:10],
                                known.get((sub["id"], metric), []))
        return (sub["id"], metric, start, end)

    buckets = {}
    orphaned = 0
    for event in events:
        if _truthy(event.get("rated")):
            continue
        key = bucket_of(event)
        if key is None:
            # Usage with no subscription cannot be priced; leave it
            # UNRATED and visible rather than folding it somewhere wrong.
            orphaned += 1
            continue
        sub = subs[key[0]]
        entry = buckets.setdefault(key, {"events": [], "owner_id": sub.get("owner_id", "")})
        entry["events"].append(event["id"])

    folding = {event_id for entry in buckets.values() for event_id in entry["events"]}
    members = {}
    for event in events:
        if _truthy(event.get("rated")) or event.get("id") in folding:
            key = bucket_of(event)
            if key is not None:
                members.setdefault(key, []).append(event)

    written = 0
    folded = 0
    late = []
    for key, entry in sorted(buckets.items(), key=lambda kv: str(kv[0])):
        sub_id, metric, start, end = key
        rows = members.get(key, [])
        quantity = sum((_dec(row.get("quantity")) for row in rows), Decimal(0))
        count = len(rows)
        cost = sum(_int(row.get("cost_minor")) for row in rows)
        values = {"quantity": str(quantity), "event_count": str(count),
                  "cost_minor": str(cost)}
        row = existing.get(key)
        if row is not None and _truthy(row.get("invoiced")):
            if any(str(row.get(field) or "") != value for field, value in values.items()):
                # Late usage for a period already billed: not decided how
                # to bill it, so it is not folded (see the module doc).
                late.append({"subscription": sub_id, "metric": metric,
                             "period_start": start, "events": len(entry["events"])})
                continue
        elif row is not None:
            if any(str(row.get(field) or "") != value for field, value in values.items()):
                object_records.update_collection_record(
                    "usage_summaries", row["id"], values, base_dir=base, actor=ACTOR)
        elif count:
            object_records.create_collection_record(
                "usage_summaries",
                {"id": object_ids.new_uuid4(), "subscription_id": sub_id,
                 "metric": metric, "period_start": start, "period_end": end,
                 **values, "invoiced": "false",
                 "owner_id": entry["owner_id"]},
                base_dir=base, actor=ACTOR)
        written += 1
        for event_id in entry["events"]:
            object_records.update_collection_record(
                "usage_events", event_id, {"rated": "true"},
                base_dir=base, actor=ACTOR)
            folded += 1

    result = {"ok": True, "today": today, "events_folded": folded,
              "summaries_written": written, "orphaned_events": orphaned}
    if late:
        result["late_for_invoiced_period"] = late
    return result
