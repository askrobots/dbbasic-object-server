"""action_counter_customer_history -- complaints per customer per month.

POST {"customer_email": "...", "since": "2026-09"}   (both optional)

A manager deciding whether to give a regular a free coffee, or whether
somebody is working the refund desk, needs one answer: how often has this
customer complained, and what did it cost? Corner Cup's managers could not
see the shop's disputes or refunds at all (owner-scoped), let alone fold
them. This folds, live and never stored (the house rule for queues and
counts: a stored tally drifts from the rows it counts):

- disputes (app-disputes), by their customer_email;
- refunds that carry a reason code (a counter correction), by the bill's
  customer;
- goodwill, by its customer_email or its order's;
- remakes, by the order's customer.

Grouped by customer (email, lower-cased; rows with none are "(no email)")
and by calendar month of when the row was written. Only rows the permission
engine lets the caller read are counted. Execute: shift lead, manager,
owner.
"""

from __future__ import annotations

import os

import object_access
import object_collections
import object_corrections
import object_records


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _visible(access, base, collection):
    try:
        # access: decided by access.visible on the same line's result
        rows = object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    return access.visible(collection, rows)


def POST(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to read customer history."}
    staff = object_corrections.staff_refusal(access, "action_counter_customer_history", doing="read customer history here")
    if staff:
        return staff
    wanted = text(request.get("customer_email")).lower()
    since = text(request.get("since"))[:7]

    orders = {text(o.get("id")): o for o in _visible(access, base, "orders")}
    invoices = {text(i.get("id")): i for i in _visible(access, base, "invoices")}
    table: dict = {}

    def add(email, when, kind, cents=0):
        email = text(email).lower() or "(no email)"
        month = text(when)[:7]
        if (wanted and email != wanted) or (since and month < since) or not month:
            return
        row = table.setdefault(email, {}).setdefault(month, {
            "month": month, "disputes": 0, "refunds": 0, "refunded_cents": 0,
            "goodwill": 0, "goodwill_cents": 0, "remakes": 0})
        row[kind] += 1
        if kind == "refunds":
            row["refunded_cents"] += cents
        if kind == "goodwill":
            row["goodwill_cents"] += cents

    for dispute in _visible(access, base, "disputes"):
        email = text(dispute.get("customer_email")) or text(
            orders.get(text(dispute.get("order_id")), {}).get("customer_email"))
        add(email, dispute.get("created_at"), "disputes")
    for refund in _visible(access, base, "refunds"):
        if not text(refund.get("reason_code")):
            continue
        invoice = invoices.get(text(refund.get("invoice_id")), {})
        add(invoice.get("customer_email"), refund.get("refunded_on") or refund.get("created_at"),
            "refunds", object_corrections.cents(refund.get("amount_cents")))
    for given in _visible(access, base, "goodwill"):
        email = text(given.get("customer_email")) or text(
            orders.get(text(given.get("order_id")), {}).get("customer_email"))
        add(email, given.get("created_at"), "goodwill", object_corrections.cents(given.get("value_cents")))
    for remake in _visible(access, base, "remakes"):
        add(orders.get(text(remake.get("order_id")), {}).get("customer_email"),
            remake.get("created_at"), "remakes")

    customers = []
    for email, months in table.items():
        rows = [months[m] for m in sorted(months, reverse=True)]
        for row in rows:
            row["complaints"] = row["disputes"] + row["refunds"] + row["goodwill"] + row["remakes"]
        customers.append({"customer": email, "months": rows,
                          "complaints": sum(r["complaints"] for r in rows)})
    customers.sort(key=lambda c: (-c["complaints"], c["customer"]))
    return {"status": 200, "ok": True, "customers": customers}
