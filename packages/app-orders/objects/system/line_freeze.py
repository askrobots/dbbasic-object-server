"""system_line_freeze -- an order line whose bill is issued or paid is not
rewritten in place.

The locked check `settled_line` on order_lines (lock `ledger`, the lock
payments, refunds and invoice lines take). The rule and its reasons live in
object_corrections; this object reads the order, the invoices billing it and
the payments against them, and asks. See object_corrections' docstring for
what Corner Cup found (a paid soup edited into a salad, an unpaid line
deleted while the invoice kept billing it).

Fails closed: invoices or payments that are installed and cannot be read
answer 503 ("try again"), never "nothing has been paid". Not installed is a
fact: an order nobody invoices on this box is not frozen by an invoice.
"""

import os

import object_collections
import object_corrections
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _rows(collection, base):
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _order(order_id, base):
    if not order_id:
        return None
    try:
        return object_records.get_collection_record("orders", order_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError,
            object_collections.CollectionNotFoundError):
        return None


def LOCKED_CHECK(request):
    action = request.get("action")
    record = request.get("record") or {}
    existing = request.get("existing")
    base = request.get("base_dir") or _base_dir()
    text = object_corrections.text
    order_ids = {text(record.get("order_id"))}
    if existing:
        order_ids.add(text(existing.get("order_id")))
    try:
        invoices = _rows("invoices", base)
        payments = _rows("payments", base)
        worst = None
        for order_id in sorted(i for i in order_ids if i):
            bills = object_corrections.bills_for_order(_order(order_id, base), invoices)
            received = object_corrections.received_cents(
                [b.get("id") for b in bills], payments)
            refusal = object_corrections.line_refusal(
                kind="order", action=action, existing=existing, record=record,
                issued_bill=any(object_corrections.issued(b) for b in bills),
                received=received)
            worst = worst or refusal
    except Exception as exc:  # noqa: BLE001 -- unknown is not "unpaid"
        return {"status": 503,
                "error": (f"Whether this order has been billed or paid cannot be read "
                          f"right now ({str(exc)[:120]}), so the line was not changed. "
                          f"Try again in a moment.")}
    if worst:
        return {"status": 409, "error": worst}
    return None
