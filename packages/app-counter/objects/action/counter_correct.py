"""action_counter_correct -- correct a PAID sale by a new record that cites
the item: a line refund (money back) or a credit note (credit against the bill).

POST {"order_line_id": "...", "quantity": "1", "reason_code": "quality",
      "settle": "refund" | "credit_note", "approval_id": "...", "note": "..."}

**What was wrong (Corner Cup, a Haiku simulation of a counter cafe).** After
payment, staff edited the order line and the invoice line in place, each
separately, with no reason and no approval; refunds carried no line, only
free text. So nobody could answer "what was refunded, for which item, and
who agreed to it", and the documents disagreed.

**What a correction is.** The original sale is left exactly as charged.
A refund is a refunds row (app-payments) carrying order_line_id,
invoice_line_id, quantity, reason_code, approved_by and approval_id; a
credit note is an invoices row of doc_type credit_note that names the
invoice it credits, with one line citing the order line (order_line_id) and
the invoice line it gives back (credits_line_id). The amount is what
those units were charged, priced the way the line was
(object_corrections.correction_amount: modifier, line discount, the line's
own tax). The ledger's locked checks refuse a line that is not on the bill's
order and a quantity that, with every refund and credit note already citing
the line, would correct more than was sold -- inside the lock, so two
cashiers cannot both give back the same soup.

**One credit-note model (with app-exchange).** A credit note is applied by
an invoice_credits row (app-invoices), written here in the same act that
issues it (source counter): the credited invoice's balance_due_cents falls
by the credit and the credit note's own balance is 0 -- exactly what
sending a credit note through the exchange does. Sending this credit note
to a trading partner later (when the invoice it credits was sent) carries
its line with ref_line_id naming the credited line, and applies nothing
twice: the exchange finds the row already written.

**Approval.** A caller who may give approvals (the permission engine lets
them create counter_approvals: shift lead, manager, owner) approves their
own correction and is stamped approved_by. Anybody else (a cashier) may
correct up to counter.refund_approval_threshold_cents without one; above it,
or for a reason code marked needs_manager, they cite an approval_id a
manager gave for this item and at least this amount, spent once by a
compare-and-set. An unset threshold is 0: every cashier correction then
needs a manager, which fails closed rather than open.

**Not here, on purpose.** Goodwill when the charge was right is
action_counter_goodwill (a goodwill record, separate from refunds); an
unpaid item is voided (action_counter_void). How the invoice's status reads
after a refund is an open owner decision (tests/test_findings_handlers M3):
this records the refund and leaves the status to system_invoice_status as it
is today. Document-level tax is not apportioned to the line (the open
tax-basis decision); the answer says so when the bill carried any.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone

import object_access
import object_collections
import object_corrections
import object_ids
import object_lines
import object_record_changes
import object_records

ACTOR = "action_counter_correct"
THRESHOLD_KEY = "counter.refund_approval_threshold_cents"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _rows(base, collection):
    try:
        # access: every row read here is filtered to the order the caller read through access.get above, and each bill and line is asked about with access.can before it is used
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _threshold(base):
    # access: box configuration
    for row in _rows(base, "app_settings"):
        if object_corrections.text(row.get("key")) == THRESHOLD_KEY:
            try:
                return max(0, int(object_corrections.text(row.get("value")) or "0"))
            except ValueError:
                return 0
    return 0


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to correct a sale."}
    settle = text(request.get("settle") or "refund")
    if settle not in ("refund", "credit_note"):
        return {"status": 400, "error": "settle is refund or credit_note."}
    line_id = text(request.get("order_line_id"))
    line = access.get("order_lines", line_id) if line_id else None
    if line is None:
        return {"status": 404, "error": f"No order line {line_id or '(none given)'}."}
    order = access.get("orders", text(line.get("order_id")))
    if order is None:
        return {"status": 404, "error": "No order for that line."}
    # access: reason codes are shop configuration every staff role reads
    reasons = object_records.read_collection_records("correction_reasons", base_dir=base)
    reason, why = object_corrections.find_reason(reasons, request.get("reason_code"), settle)
    if reason is None:
        return {"status": 422, "error": why}
    quantity = text(request.get("quantity") or "1")

    bills = [b for b in object_corrections.bills_for_order(order, _rows(base, "invoices"))
             if access.can("read", "invoices", b)]
    payments = _rows(base, "payments")
    paid_bills = [b for b in bills
                  if object_corrections.received_cents([b.get("id")], payments) > 0]
    if not paid_bills:
        return {"status": 409,
                "error": ("Nothing has been paid on this sale, so there is nothing to correct "
                          "after payment: void the item instead (action_counter_void).")}
    bill = paid_bills[0]
    invoice_lines = _rows(base, "invoice_lines")
    billing = next((row for row in invoice_lines
                    if text(row.get("order_line_id")) == line_id
                    and text(row.get("invoice_id")) == text(bill.get("id"))
                    and access.can("read", "invoice_lines", row)), None)
    already = object_corrections.corrected_quantity(
        line_id, refunds=_rows(base, "refunds"), invoices=_rows(base, "invoices"),
        invoice_lines=invoice_lines)
    refusal = object_corrections.ceiling_refusal(line, quantity, already)
    if refusal:
        return {"status": 409, "error": refusal}
    amount = object_corrections.correction_amount(line, quantity)
    if amount <= 0:
        return {"status": 409, "error": "Those units were charged nothing; there is nothing to give back."}

    # Approval.
    who = access.user_id
    approval = None
    may_approve = access.can("create", "counter_approvals", None)
    needs = (not may_approve) and (amount > _threshold(base)
                                   or object_corrections.truthy(reason.get("needs_manager")))
    approved_by = who if may_approve else ""
    if needs:
        approval_id = text(request.get("approval_id"))
        if not approval_id:
            return {"status": 403, "approval_required": True, "amount_cents": amount,
                    "error": (f"A correction of {amount} needs a manager's approval (the shop's "
                              f"limit without one is {_threshold(base)}"
                              + (", and this reason always needs one" if object_corrections.truthy(
                                  reason.get("needs_manager")) else "")
                              + "). Ask a manager to approve it and pass approval_id.")}
        approval = access.get("counter_approvals", approval_id)
        refusal = object_corrections.approval_refusal(
            approval, kind=settle, order_line_id=line_id, amount=amount, caller=who)
        if refusal:
            return {"status": 403, "error": refusal}
        approved_by = text(approval.get("owner_id"))

    today = date.today().isoformat()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    actor = f"{ACTOR}:{who}"
    note = text(request.get("note"))[:300]
    record_id = object_ids.new_uuid4()
    used_for = f"{'refunds' if settle == 'refund' else 'invoices'}/{record_id}"
    if approval is not None:
        try:
            # access: system write after access check above (access.get on the approval)
            object_records.update_collection_record(
                "counter_approvals", approval["id"], {"used_at": now, "used_for": used_for},
                base_dir=base, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(approval))
        except Exception as exc:  # noqa: BLE001
            return {"status": 409, "error": f"That approval could not be spent ({str(exc)[:160]}); "
                                            f"it may have just been used. Nothing was recorded."}

    reason_text = f"{text(reason.get('label'))}" + (f": {note}" if note else "")
    try:
        if settle == "refund":
            result = _refund(base, record_id, bill, payments, line, billing, quantity, amount,
                             reason, reason_text, approval, approved_by, today, actor)
        else:
            result = _credit_note(base, record_id, bill, order, line, billing, quantity, amount,
                                  reason, note, approved_by, today, actor)
    except Exception as exc:  # noqa: BLE001
        if approval is not None:
            try:
                # access: system write after access check above (giving back the approval this call spent)
                object_records.update_collection_record(
                    "counter_approvals", approval["id"], {"used_at": "", "used_for": ""},
                    base_dir=base, actor=actor, preserve_read_only=True)
            except Exception:
                pass
        status = getattr(exc, "status", None)
        return {"status": status if isinstance(status, int) and 400 <= status < 600 else 409,
                "error": f"Nothing was recorded: {str(exc)[:240]}"}
    if isinstance(result, dict) and result.get("status", 200) != 200:
        return result
    document_tax = object_corrections.cents(bill.get("tax_cents"))
    out = {"status": 200, "ok": True, "settle": settle, "amount_cents": amount,
           "order_line_id": line_id, "quantity": quantity, "reason_code": text(reason.get("code")),
           "approved_by": approved_by, **result}
    if document_tax and not object_corrections.cents(line.get("tax_rate_bps")):
        out["note"] = ("The bill's tax was worked out over the whole sale; none of it was given "
                       "back with this line. How much belongs to one item is a decision the "
                       "shop owner has not made yet.")
    return out


def _refund(base, record_id, bill, payments, line, billing, quantity, amount, reason,
            reason_text, approval, approved_by, today, actor):
    text = object_corrections.text
    refunds = _rows(base, "refunds")
    candidates = []
    for payment in payments:
        if (text(payment.get("invoice_id")) != text(bill.get("id"))
                or text(payment.get("status") or "received") != "received"):
            continue
        given = sum(object_corrections.cents(r.get("amount_cents")) for r in refunds
                    if text(r.get("payment_id")) == text(payment.get("id")))
        if object_corrections.cents(payment.get("amount_cents")) - given >= amount:
            candidates.append(payment)
    if not candidates:
        return {"status": 409,
                "error": (f"No single payment on this bill has {amount} left to give back; "
                          f"nothing was recorded.")}
    payment = candidates[0]
    row = {"id": record_id, "payment_id": payment["id"], "invoice_id": text(bill.get("id")),
           "amount_cents": str(amount), "reason": reason_text, "refunded_on": today,
           "order_line_id": text(line.get("id")), "quantity": quantity,
           "reason_code": text(reason.get("code")), "approved_by": approved_by,
           "owner_id": text(payment.get("owner_id"))}
    if billing:
        row["invoice_line_id"] = text(billing.get("id"))
    if approval is not None:
        row["approval_id"] = text(approval.get("id"))
    # access: system write after access check above (the caller read the order and its bill)
    stored = object_records.create_collection_record("refunds", row, base_dir=base, actor=actor)
    return {"refund_id": stored["id"], "payment_id": payment["id"]}


def _credit_note(base, record_id, bill, order, line, billing, quantity, amount, reason, note,
                 approved_by, today, actor):
    text = object_corrections.text
    net = object_lines.line_amounts({**line, "quantity": quantity})
    number = f"CN-{text(bill.get('number'))}-{record_id[:6].upper()}"
    header = {"id": record_id, "doc_type": "credit_note", "number": number,
              "customer_id": text(bill.get("customer_id")),
              "customer_name": text(bill.get("customer_name")) or "Customer",
              "customer_email": text(bill.get("customer_email")),
              "currency": text(bill.get("currency")) or "USD",
              "status": "sent", "issue_date": today,
              "subtotal_cents": str(net["line_total_cents"]),
              "tax_cents": str(net["line_tax_cents"]), "total_cents": str(amount),
              "source_order_id": text(order.get("id")),
              "credits_invoice_id": text(bill.get("id")),
              "reason_code": text(reason.get("code")), "approved_by": approved_by,
              "notes": (f"Credits {text(bill.get('number'))}: {text(line.get('description'))} "
                        f"x {quantity} ({text(reason.get('label'))})" + (f". {note}" if note else "")),
              "owner_id": text(bill.get("owner_id"))}
    # access: system write after access check above (the caller read the order and its bill)
    object_records.create_collection_record("invoices", header, base_dir=base, actor=actor)
    # Priced exactly as the order line was (unit price plus modifier, its
    # discount and its own tax rate), so the credit line folds to the same
    # amount under object_lines as the units it credits.
    credit_line = {"id": object_ids.new_uuid4(), "invoice_id": record_id,
                   "description": f"Credit: {text(line.get('description'))}",
                   "quantity": quantity,
                   "unit_price_cents": str(object_corrections.cents(line.get("unit_price_cents"))
                                           + object_corrections.cents(line.get("modifier_cents"))),
                   "order_line_id": text(line.get("id")),
                   "owner_id": text(bill.get("owner_id"))}
    if billing:
        credit_line["credits_line_id"] = text(billing.get("id"))
    # unit_code: what the quantity counts (app-exchange's units on lines),
    # so one bag credited is sent as one bag, not as one "one".
    for field in ("unit_code", "discount_bps", "tax_rate_bps"):
        if text(line.get(field)):
            credit_line[field] = text(line.get(field))
    amounts = object_lines.line_amounts(credit_line)
    credit_line["line_total_cents"] = str(amounts["line_total_cents"])
    credit_line["line_tax_cents"] = str(amounts["line_tax_cents"])
    try:
        # access: system write after access check above (the credit note this call just raised)
        object_records.create_collection_record("invoice_lines", credit_line, base_dir=base,
                                                actor=actor, preserve_read_only=True)
    except Exception:
        # The ceiling refused inside the lock (a racing correction took the
        # last unit): the header must not stand alone as an empty credit.
        # access: system write after access check above (taking back the header this call wrote)
        object_records.update_collection_record("invoices", record_id, {"status": "void"},
                                                base_dir=base, actor=actor)
        raise
    # Applied in the same act that issues it, as the exchange applies a
    # credit note it sends: the bill owes this much less, and the credit
    # note itself is not money anybody owes. Without this row the credit
    # note read as a balance due and the bill it credits did not move.
    credit_id = object_ids.new_uuid4()
    try:
        # access: system write after access check above (applying the credit note this call just raised to the bill the caller read)
        object_records.create_collection_record("invoice_credits", {
            "id": credit_id, "credit_note_id": record_id,
            "invoice_id": text(bill.get("id")), "amount_cents": str(amount),
            "applied_on": today, "source": "counter",
            "owner_id": text(bill.get("owner_id"))}, base_dir=base, actor=actor)
    except Exception:
        # A credit note that reduces nothing is the bug this exists to stop:
        # take back the header (its line stays as the record, at a void note).
        # access: system write after access check above (taking back the header this call wrote)
        object_records.update_collection_record("invoices", record_id, {"status": "void"},
                                                base_dir=base, actor=actor)
        raise
    return {"credit_note_id": record_id, "number": number, "invoice_credit_id": credit_id}


def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"{_t(request.get('settle')) or 'refund'} of {_t(request.get('quantity')) or '1'} ({_t(request.get('reason_code'))})" + (f": {_t(request.get('note'))}" if _t(request.get("note")) else "")):
        return _post(request)
