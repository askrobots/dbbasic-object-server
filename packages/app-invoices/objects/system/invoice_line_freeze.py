"""system_invoice_line_freeze -- an invoice line on an issued or paid bill
is not rewritten in place.

The locked check `settled_line` on invoice_lines (lock `ledger`). The rule
and its reasons live in object_corrections, shared with app-orders'
system_line_freeze so an order line and the invoice line billing it are
frozen by the same sentence. Corner Cup edited a paid invoice line from soup
to salad and left a "paid" invoice with 150 due; the order said something
else again.

A line may still be ADDED to an issued, unpaid invoice (checkout raises the
invoice as sent and then writes its lines), never to a paid one. Fails
closed on an unreadable invoice or payments.
"""

import os

import object_collections
import object_corrections
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _invoice(invoice_id, base):
    if not invoice_id:
        return None
    try:
        return object_records.get_collection_record("invoices", invoice_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError,
            object_collections.CollectionNotFoundError):
        return None


def _rows(collection, base):
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _credit_ceiling(record, base):
    """A credit-note line citing an order line must not, with the refunds
    and other credit-note lines citing it, correct more than was sold: a
    refund and a credit note for the same soup are one correction made
    twice. Raises on an unreadable collection (the caller answers 503)."""
    line_id = object_corrections.text(record.get("order_line_id"))
    if not line_id:
        return None
    line = next((row for row in _rows("order_lines", base)
                 if object_corrections.text(row.get("id")) == line_id), None)
    already = object_corrections.corrected_quantity(
        line_id, refunds=_rows("refunds", base), invoices=_rows("invoices", base),
        invoice_lines=_rows("invoice_lines", base))
    return object_corrections.ceiling_refusal(line, record.get("quantity"), already)


def LOCKED_CHECK(request):
    action = request.get("action")
    record = request.get("record") or {}
    existing = request.get("existing")
    base = request.get("base_dir") or _base_dir()
    text = object_corrections.text
    invoice_ids = {text(record.get("invoice_id"))}
    if existing:
        invoice_ids.add(text(existing.get("invoice_id")))
    try:
        try:
            payments = object_records.read_collection_records("payments", base_dir=base)
        except object_collections.CollectionNotFoundError:
            payments = []
        worst = None
        for invoice_id in sorted(i for i in invoice_ids if i):
            invoice = _invoice(invoice_id, base)
            if invoice and text(invoice.get("doc_type")) == "credit_note" and action == "create":
                worst = worst or _credit_ceiling(record, base)
                continue
            if not object_corrections.is_bill(invoice):
                continue
            refusal = object_corrections.line_refusal(
                kind="invoice", action=action, existing=existing, record=record,
                issued_bill=object_corrections.issued(invoice),
                received=object_corrections.received_cents([invoice_id], payments))
            worst = worst or refusal
    except Exception as exc:  # noqa: BLE001
        return {"status": 503,
                "error": (f"Whether this invoice has been issued or paid cannot be read "
                          f"right now ({str(exc)[:120]}), so the line was not changed. "
                          f"Try again in a moment.")}
    if worst:
        return {"status": 409, "error": worst}
    return None
