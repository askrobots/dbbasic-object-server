"""action_subscription_credit_unused -- staff end a subscription now and
credit the unused part of the period already billed.

POST {"subscription_id": "...", "as_of": "2026-07-10", "reason": "..."}

**Decision 4 (owner, 2026-11-30).** The base fee is billed in advance, and
cancellation runs to the end of the period: the subscriber's own
cancel_at_period_end keeps the service they paid for and bills no further
period. Staff MAY instead end it now and issue a pro-rata credit note for
the days not used. That is this action; nothing else gives money back for a
period, and a subscriber cannot run it.

**The credit.** The invoice line that billed the current period's base fee
in advance (the line the biller stamped with service_start equal to the
period's start) is credited for the days from `as_of` (default today) to
the period's end, of the days in the period:

    credit = round_half_up(line_total x unused_days / period_days)

by a credit note citing that invoice and line, applied at once with an
invoice_credits row -- so the invoice owes that much less, or reads
credit_owed when it was paid, until a refund citing the credit note pays it
out (status follows the money, decision 1). The subscription is moved to
canceled. On accrual books the credit note reverses revenue; what it
reverses of revenue not yet released from Deferred Revenue is NOT
separated here (see docs/logic-decisions.md, the open questions).

**Refuses, writing nothing:** a caller who is not signed in or may not
update the subscription, a subscription already canceled, a period whose
base fee was not billed in advance (nothing to credit), an `as_of` outside
the period, and a credit that would be zero.
"""

from __future__ import annotations

import os
from datetime import date

import object_access
import object_ids
import object_records

ACTOR = "action_subscription_credit_unused"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _int(value):
    try:
        return int(_text(value) or "0")
    except ValueError:
        return 0


def prorata(amount, unused_days, period_days):
    """round_half_up(amount x unused / period), in whole minor units."""
    if period_days <= 0 or unused_days <= 0 or amount <= 0:
        return 0
    unused_days = min(unused_days, period_days)
    return (2 * amount * unused_days + period_days) // (2 * period_days)


def POST(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to credit a subscription."}
    sub_id = _text(request.get("subscription_id"))
    sub = access.get("subscriptions", sub_id) if sub_id else None
    if sub is None:
        return {"status": 404, "error": f"No subscription {sub_id or '(none given)'}."}
    if not access.can("update", "subscriptions", sub):
        return {"status": 403, "error": "Only staff end a subscription early with a credit."}
    if _text(sub.get("status")) == "canceled":
        return {"status": 409, "error": "That subscription is already canceled."}
    start = _text(sub.get("current_period_start"))[:10]
    end = _text(sub.get("current_period_end"))[:10]
    as_of = _text(request.get("as_of"))[:10] or date.today().isoformat()
    try:
        period_days = (date.fromisoformat(end) - date.fromisoformat(start)).days
        unused = (date.fromisoformat(end) - date.fromisoformat(as_of)).days
    except ValueError:
        return {"status": 409, "error": "The subscription's period or as_of is not a date."}
    if not (start <= as_of <= end):
        return {"status": 409, "error": f"as_of must fall in the current period ({start} to {end})."}

    marker = f"subscriptions/{sub['id']}:"
    # What was billed decides whether and how much is credited: every
    # invoice and line of this subscription is read, and the credit is
    # refused when a require rule hides any of them from the caller.
    # access: gate evidence (unfenced; refuses if any row is fenced)
    invoices = {row["id"]: row for row in object_records.read_collection_records(
        "invoices", base_dir=base)
        if (_text(row.get("generated_from")).startswith(marker)
            or f"[{marker}" in _text(row.get("notes")))
        and _text(row.get("status")) != "void"}
    access.refuse_if_fenced("invoices", invoices.values())
    # access: gate evidence (unfenced; refuses if any row is fenced)
    lines = [line for line in object_records.read_collection_records("invoice_lines", base_dir=base)
             if line.get("invoice_id") in invoices]
    access.refuse_if_fenced("invoice_lines", lines)
    billed = next((line for line in lines
                   if _text(line.get("service_start"))[:10] == start), None)
    if billed is None:
        return {"status": 409,
                "error": ("This period's base fee was not billed in advance, so there is no "
                          "unused part of it to credit. Cancel at period end instead.")}
    bill = invoices[billed["invoice_id"]]
    amount = prorata(_int(billed.get("line_total_cents")), unused, period_days)
    if amount <= 0:
        return {"status": 409, "error": "Nothing of the period is left unused to credit."}

    who = access.user_id
    actor = f"{ACTOR}:{who}"
    reason = _text(request.get("reason"))[:300]
    note_id, line_id, credit_id = (object_ids.new_uuid4() for _ in range(3))
    number = f"CN-{_text(bill.get('number'))}-{note_id[:6].upper()}"
    # access: system write after access check above (staff may update this subscription)
    object_records.create_collection_record("invoices", {
        "id": note_id, "doc_type": "credit_note", "number": number,
        "customer_id": _text(bill.get("customer_id")),
        "customer_name": _text(bill.get("customer_name")) or "Customer",
        "customer_email": _text(bill.get("customer_email")),
        "currency": _text(bill.get("currency")) or "USD", "status": "sent",
        "issue_date": as_of, "subtotal_cents": str(amount), "total_cents": str(amount),
        "credits_invoice_id": bill["id"], "approved_by": who,
        "notes": (f"Unused {unused} of {period_days} days of {start} to {end}, ended early"
                  + (f": {reason}" if reason else "")),
        "owner_id": _text(bill.get("owner_id"))}, base_dir=base, actor=actor, row_check=access.row_check("create", "invoices"))
    # access: system write after access check above (the credit note this call just raised)
    object_records.create_collection_record("invoice_lines", {
        "id": line_id, "invoice_id": note_id,
        "description": f"Credit: unused {as_of} to {end}", "quantity": "1",
        "unit_price_cents": str(amount), "line_total_cents": str(amount),
        "credits_line_id": billed["id"], "owner_id": _text(bill.get("owner_id"))},
        base_dir=base, actor=actor, preserve_read_only=True, row_check=access.row_check("create", "invoice_lines"))
    # access: system write after access check above (applying the credit note this call just raised)
    object_records.create_collection_record("invoice_credits", {
        "id": credit_id, "credit_note_id": note_id, "invoice_id": bill["id"],
        "amount_cents": str(amount), "applied_on": as_of, "source": "manual",
        "owner_id": _text(bill.get("owner_id"))}, base_dir=base, actor=actor, row_check=access.row_check("create", "invoice_credits"))
    # access: system write after access check above (staff may update this subscription)
    object_records.update_collection_record(
        "subscriptions", sub["id"], {"status": "canceled"}, base_dir=base, actor=actor, row_check=access.row_check("update", "subscriptions"))
    return {"status": 200, "ok": True, "subscription_id": sub["id"], "credit_note_id": note_id,
            "number": number, "amount_cents": amount, "unused_days": unused,
            "period_days": period_days, "invoice_id": bill["id"]}
