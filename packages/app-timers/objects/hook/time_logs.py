"""Pre-write hook for time_logs: the gate between hours and money.

Consulting hours are a usage metric with an approval gate, and this is
the gate. Three things happen here and nowhere else:

**Nothing is submitted while the clock is running.** An entry with no
ended_at has no duration, and billing a duration that is still growing
means the number on the invoice was never the number anyone approved.

**Nobody approves their own hours.** An approval you can grant yourself
is not an approval -- it is a formality with an audit trail. This is the
one rule here that exists for the reader of the invoice rather than for
the person entering time.

**Approval stamps the rate.** The card in force on the day the work
happened is resolved and written onto the entry (docs/logic-decisions.md
#1), so a rate change next quarter cannot reprice work already approved,
and "why am I being charged this?" stays answerable years later via
rate_card_id.

After that the entry is frozen -- but that is no longer said here. The
schema's `locked_when` on approved/billed (only status, invoice_id and
notes may still change; no delete), checked by object_records inside the
write lock for every writer, is the whole rule, and `transitions` leaves
billed terminal. The hook's copy of it ran before the lock, never saw a
DELETE, and never saw a storage-level writer. The invoice generator, a
trusted server-side writer, moves approved to billed and stamps invoice_id
through the `except` fields.
"""

import os
from datetime import datetime, timezone

import object_rates
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _truthy(value):
    return str(value or "").strip().lower() in ("true", "1", "yes", "on")


def _int(value):
    try:
        return int(str(value or "0").strip() or 0)
    except (TypeError, ValueError):
        return 0


def BEFORE_WRITE(request):
    action = request.get("action")
    if action not in ("create", "update"):
        # Every rule below reads "what status would this record have", and
        # was written when only create and update arrived here. A delete of
        # an approved entry has that status and no approved `existing`, so
        # it ran the APPROVAL gate: the owner was refused for "approving
        # their own hours" and anybody else got a rate stamp back. Neither
        # is a decision about a delete, so this hook takes no position on
        # one. Whether approved or billed time may be deleted is the
        # schema's `locked_when` rule (it may not), judged on the stored
        # row inside the write lock.
        return None
    record = dict(request.get("record") or {})
    existing = request.get("existing") or {}
    subject = request.get("subject") or {}
    actor = str(subject.get("user_id") or "")

    was = str(existing.get("status") or "") if action == "update" else ""
    now = str(record.get("status") or existing.get("status") or "draft")

    # --- submitting ------------------------------------------------------
    if now == "submitted" and was != "submitted":
        ended = str(record.get("ended_at") or existing.get("ended_at") or "").strip()
        running = _truthy(record.get("is_running", existing.get("is_running")))
        if running or not ended:
            return {"error": ("Stop the timer before submitting. An entry that "
                              "is still running has no duration to approve."),
                    "status": 400}
        if _int(record.get("duration_seconds", existing.get("duration_seconds"))) <= 0:
            return {"error": "A time entry with no elapsed time has nothing to bill.",
                    "status": 400}

    # --- approving -------------------------------------------------------
    if now == "approved" and was != "approved":
        merged = {**existing, **record}
        if not _truthy(merged.get("billable")):
            return {"error": ("Only billable time can be approved for billing. "
                              "Mark it billable, or leave it as recorded work."),
                    "status": 400}
        owner = str(merged.get("owner_id") or "")
        if actor and owner and actor == owner:
            return {"error": ("Time is approved by somebody other than the "
                              "person who logged it. An approval you can grant "
                              "yourself is not an approval."), "status": 403}

        try:
            cards = object_records.read_collection_records(
                "rate_cards", base_dir=_base_dir())
        except Exception:
            cards = []
        rated = object_rates.rate_entry(merged, cards)
        if rated["unrated_reason"]:
            return {"error": (f"No rate applies to this time: "
                              f"{rated['unrated_reason']}. Add a rate card "
                              f"before approving it, or the hours would be "
                              f"approved at nothing."), "status": 409}

        record["hourly_rate_cents"] = str(rated["rate_cents"])
        record["amount_cents"] = str(rated["amount_cents"])
        record["rate_card_id"] = rated["rate_card_id"]
        record["approved_by"] = actor
        record["approved_at"] = datetime.now(timezone.utc).isoformat()
        return {"record": record}

    return None
