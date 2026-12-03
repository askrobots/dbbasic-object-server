"""action_counter_pay -- a cashier takes payment for a sale at the counter.

POST {"invoice_id": "..." | "order_id": "...", "amount_cents": "650", "method": "cash"}

Payments are recorded by role:manager over the records API (app-payments
0.8.0 took the grant away from customers, who owned the invoices they could
mark paid). A cashier is the person who actually takes the money at a
counter, and Corner Cup's cashiers had no way to record it except the
owner's login. Granting cashiers create on payments would not do: a
payment's invoice_id declares relation.requires update, so they would also
need update on invoices -- the power to reprice and void bills.

So this action records it, in process, for a bill the caller may read: the
amount defaults to the open balance, and the ledger's locked check
(hook_payments.LOCKED_CHECK, every writer) still refuses anything over it.
The payment is filed under the bill's owner, as checkout and the Stripe
webhook file theirs, and attributed to the cashier in the change log
(actor "action_counter_pay:<user>").
"""

from __future__ import annotations

import os
from datetime import date

import object_access
import object_corrections
import object_ids
import object_record_changes
import object_records

ACTOR = "action_counter_pay"
METHODS = ("cash", "card", "check", "transfer", "other")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to take a payment."}
    staff = object_corrections.staff_refusal(access, "action_counter_pay", doing="take a payment here")
    if staff:
        return staff
    invoice = None
    if text(request.get("invoice_id")):
        invoice = access.get("invoices", text(request.get("invoice_id")))
    elif text(request.get("order_id")):
        order = access.get("orders", text(request.get("order_id")))
        if order is not None:
            # access: filtered to the order read through access.get above, and each bill asked about with access.can
            bills = object_corrections.bills_for_order(
                order, object_records.read_collection_records("invoices", base_dir=base))
            bills = [b for b in bills if object_corrections.issued(b)
                     and access.can("read", "invoices", b)]
            invoice = bills[0] if bills else None
    if invoice is None:
        return {"status": 404, "error": "No bill to take payment for."}
    method = text(request.get("method") or "cash")
    if method not in METHODS:
        return {"status": 400, "error": f"method is one of {', '.join(METHODS)}."}
    balance = object_corrections.cents(invoice.get("balance_due_cents"))
    amount = object_corrections.cents(request.get("amount_cents") or balance)
    if amount <= 0:
        return {"status": 409, "error": "Nothing is owed on this bill."}
    row = {"id": object_ids.new_uuid4(), "invoice_id": text(invoice.get("id")),
           "amount_cents": str(amount), "method": method,
           "received_on": date.today().isoformat(), "status": "received",
           "reference": text(request.get("reference"))[:120],
           "owner_id": text(invoice.get("owner_id"))}
    try:
        # access: system write after access check above (access.get on the bill)
        stored = object_records.create_collection_record(
            "payments", row, base_dir=base, actor=f"{ACTOR}:{access.user_id}")
    except object_records.CheckRefusedError as exc:
        return {"status": exc.status, "error": str(exc)}
    return {"status": 200, "ok": True, "payment_id": stored["id"],
            "invoice_id": row["invoice_id"], "amount_cents": amount}


def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"payment taken at the counter ({_t(request.get('method')) or 'cash'})"):
        return _post(request)
