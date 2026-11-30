"""system_invoice_status -- HANDLES payment, refund and credit writes; the
invoice's status follows the money the moment it moves.

The event-driven half of invoice aging (plan/payments-spec.md slice 2):
a customer who just paid must not stay "overdue" until tomorrow's daemon
pass; the time-driven half (sent -> overdue, dunning escalation) lives in
system_invoice_aging, per docs/logic-decisions.md #2.

**Status follows the money (the owner's decision, 2026-11-30).** An issued
invoice's total never changes. Its status is read off what was received,
refunded and credited, by object_corrections.money_status, every time one
of those moves: paid, partial, sent, credit_owed (the shop owes the
customer), refunded (credited away and the money given back) or credited
(credited away, nothing paid). overdue is kept while anything is still
owed; turning sent into overdue is the aging pass's. draft and void are a
person's and are never moved here.

What this used to get wrong (findings M3, M4): it computed paid -> sent for
a fully refunded invoice, a bounced cheque or a deleted payment, the
invoices ladder refused the move (paid allowed only partial) and the
refusal was swallowed, so the invoice stayed `paid` with the whole balance
owing and nobody dunned it. invoices v13 lets any money state follow any
other, because money can move back.

The money is read from the invoice's DERIVED fields (payments_received_cents,
refunded_cents, credited_cents: rollups the storage layer recomputed before
dispatch), never re-summed here.

A DELETED payment, refund or credit is followed too: the row is gone by
dispatch time, so its invoice_id comes from the change log's before-image.
"""

import os

import object_corrections
import object_record_changes
import object_records

HANDLES = [
    "payments.record.created",
    "payments.record.updated",
    "payments.record.deleted",
    "refunds.record.created",
    "refunds.record.deleted",
    "invoice_credits.record.created",
    "invoice_credits.record.updated",
    "invoice_credits.record.deleted",
]

ACTOR = "system_invoice_status"
_SOURCES = ("payments", "refunds", "invoice_credits")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _deleted_invoice_id(collection, record_id, base):
    """The invoice a just-deleted row belonged to, from the newest
    change-log entry's before-image, or "" when it cannot be told."""
    try:
        change = object_record_changes.latest_record_change(
            collection, record_id, base_dir=base)
    except Exception:
        return ""
    before = (change or {}).get("before") or {}
    return str(before.get("invoice_id") or "")


def follow(invoice_id, base, actor=ACTOR):
    """Move one invoice's status to what its money says. Returns the
    handler's answer. Shared with the aging pass's fall-back."""
    try:
        invoice = object_records.get_collection_record("invoices", invoice_id, base_dir=base)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}
    if not object_corrections.is_bill(invoice):
        return {"ok": True, "skipped": "not an invoice (a quote or credit note)"}
    status = str(invoice.get("status") or "")
    if status not in object_corrections.MONEY_STATES:
        return {"ok": True, "skipped": f"status {status!r} not auto-flipped"}
    new_status = object_corrections.money_status(
        status, total=invoice.get("total_cents"),
        received=invoice.get("payments_received_cents"),
        refunded=invoice.get("refunded_cents"),
        credited=invoice.get("credited_cents"))
    if new_status == status:
        return {"ok": True, "skipped": "status already correct"}
    try:
        object_records.update_collection_record(
            "invoices", invoice_id, {"status": new_status}, base_dir=base, actor=actor)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}
    return {"ok": True, "invoice": invoice_id, "status": new_status}


def EVENT(request):
    collection = str(request.get("collection") or "")
    record_id = str(request.get("record_id") or "")
    if not record_id:
        return {"ok": True, "skipped": "no record id"}
    if collection not in _SOURCES:
        return {"ok": True, "skipped": "not a money event"}
    base = _base_dir()
    action = str(request.get("action") or "")

    try:
        row = object_records.get_collection_record(collection, record_id, base_dir=base)
        invoice_id = row.get("invoice_id", "")
    except Exception:
        if action not in ("delete", "deleted"):
            return {"ok": True, "skipped": "source row gone"}
        invoice_id = _deleted_invoice_id(collection, record_id, base)
        if not invoice_id:
            return {"ok": True, "skipped": "source row gone; its invoice "
                                           "is not in the change log"}
    if not invoice_id:
        return {"ok": True, "skipped": "no invoice"}
    return follow(invoice_id, base)


POST = EVENT
