"""system_usage_rollup -- fold events into the buckets rating reads.

POST {today?} -- walks unrated usage_events, groups them by
(subscription, metric, the subscription's current period), and writes or
updates the matching usage_summaries row, marking the events rated.

Why a fold at all, when rating could sum events directly: a month of
per-request rows must not be part of every invoice render, and pricing
must not be welded to the write side's shape. With this bucket in
between, metering can start batching later and no pricing code changes
(plan/billing-metering-spec.md section 2).

Idempotent by construction rather than by marker. A summary is not
incremented; it is DERIVED. For one (subscription, metric), every rated
event is counted in exactly one summary, so the current period's bucket is

    (events already rated + events folded this pass) - every OTHER summary

and writing that value twice writes the same value. That is what makes a
re-run after a crash add nothing twice. It used to be an increment, written
before the events were marked rated, so a crash between the two counted the
same events again on the next pass (7 + 9 calls read 32 over 4 events).
The subtraction also covers the period closing in between: if the biller
invoiced a summary that already counted the not-yet-marked events and then
advanced, the next pass finds them in the closed summary and adds nothing
to the new one. A derivation that would come out negative (the facts and
the buckets disagree) is reported and not written.

Which bucket an event lands in is unchanged: the subscription's CURRENT
period at fold time, so late usage counts against the period in which it
was folded. Bucketing by occurred_at instead is an open owner decision
(late usage for a period already invoiced would need its own billing rule).

Costs are summed alongside quantities, which is what makes margin per
customer per metric a read.
"""

import os
from datetime import date
from decimal import Decimal, InvalidOperation

import object_ids
import object_records

ACTOR = "system_usage_rollup"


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
        summaries = object_records.read_collection_records("usage_summaries", base_dir=base)
    except Exception:
        # Could not look. Folding now would derive each bucket against no
        # other summaries (counting every rated event ever) or create a
        # second bucket for one period; leave the events unrated instead.
        return {"ok": True, "skipped": "usage_summaries unreadable; nothing folded",
                "today": today}

    existing = {(s.get("subscription_id"), s.get("metric"),
                 s.get("period_start"), s.get("period_end")): s for s in summaries}

    buckets = {}
    folded = 0
    orphaned = 0
    for event in events:
        if _truthy(event.get("rated")):
            continue
        sub = subs.get(event.get("subscription_id"))
        if sub is None:
            # Usage with no subscription cannot be priced; leave it
            # UNRATED and visible rather than folding it somewhere wrong.
            orphaned += 1
            continue
        key = (sub["id"], str(event.get("metric") or ""),
               str(sub.get("current_period_start") or "")[:10],
               str(sub.get("current_period_end") or "")[:10])
        entry = buckets.setdefault(key, {"events": [],
                                         "owner_id": sub.get("owner_id", "")})
        entry["events"].append(event["id"])
        folded += 1

    folding = {event_id for entry in buckets.values() for event_id in entry["events"]}

    def counted(rows):
        """(quantity, count, cost) of events that are, or are about to be, rated."""
        quantity, count, cost = Decimal(0), 0, 0
        for row in rows:
            quantity += _dec(row.get("quantity"))
            count += 1
            cost += _int(row.get("cost_minor"))
        return quantity, count, cost

    written = 0
    inconsistent = []
    for key, entry in sorted(buckets.items(), key=lambda kv: str(kv[0])):
        sub_id, metric, start, end = key
        facts = [e for e in events
                 if e.get("subscription_id") == sub_id
                 and str(e.get("metric") or "") == metric
                 and (_truthy(e.get("rated")) or e.get("id") in folding)]
        quantity, count, cost = counted(facts)
        for other_key, other in existing.items():
            if other_key[:2] == (sub_id, metric) and other_key != key:
                quantity -= _dec(other.get("quantity"))
                count -= _int(other.get("event_count"))
                cost -= _int(other.get("cost_minor"))
        if quantity < 0 or count < 0:
            inconsistent.append({"subscription": sub_id, "metric": metric,
                                 "period_start": start,
                                 "error": "summaries count more than the events behind them"})
            continue
        values = {"quantity": str(quantity), "event_count": str(count),
                  "cost_minor": str(cost)}
        row = existing.get(key)
        if row is not None:
            if any(str(row.get(field) or "") != value for field, value in values.items()):
                object_records.update_collection_record(
                    "usage_summaries", row["id"], values, base_dir=base, actor=ACTOR)
        elif count:   # nothing left to count here: the events are already in another bucket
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

    result = {"ok": True, "today": today, "events_folded": folded,
              "summaries_written": written, "orphaned_events": orphaned}
    if inconsistent:
        result["inconsistent"] = inconsistent
    return result
