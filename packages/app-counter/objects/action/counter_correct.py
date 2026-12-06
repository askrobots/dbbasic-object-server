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
Every correction is a CREDIT NOTE, because a debt is cancelled only by a
credit note (the owner's decision of 2026-11-30): an invoices row of
doc_type credit_note that names the invoice it credits, with one line
citing the order line (order_line_id) and the invoice line it gives back
(credits_line_id), priced as the bill priced that line -- its unit price,
discount and stamped tax rate (object_corrections.credit_note_documents).
settle=refund is that credit note PLUS the money back: a refunds row citing
the credit note (credit_note_id), the line, quantity, reason_code,
approved_by and approval_id. "Refund this sale" therefore leaves the
invoice reading paid for what was kept, or refunded when all of it came
back, with nothing due; before this the refund alone left the debt
standing, and the invoice was dunned for the soup it had refunded. The
ledger's locked checks refuse a line that is not on the bill's order and a
quantity that, with every credit note already citing the line, would
correct more than was sold -- inside the lock, so two cashiers cannot both
give back the same soup. The units are counted once, on the credit note's
line; the refund that pays it out is capped at the credit note's value.

**One credit-note model (with app-exchange).** A credit note is applied by
an invoice_credits row (app-invoices), written here in the same act that
issues it (source counter): the credited invoice's balance_due_cents falls
by the credit and the credit note's own balance is 0 -- exactly what
sending a credit note through the exchange does. Sending this credit note
to a trading partner later (when the invoice it credits was sent) carries
its line with ref_line_id naming the credited line, and applies nothing
twice: the exchange finds the row already written.

**Who (app-counter 0.10.0, the owner's decision B3b of 2026-12-06).** A
refund or a credit note is a manager's. With permission enforcement on,
the caller's role must be one that may create every money row the
correction writes -- invoice_credits, and refunds for settle=refund --
which role:manager and role:owner hold and a cashier or shift lead does
not; a cashier with a manager's approval is refused too, because the
decision is who gives money back, not who carries it out. The threshold
and approvals below are what an UNENFORCED box still uses, unchanged.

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
unpaid item is voided (action_counter_void). The invoice's status follows
the money (system_invoice_status): it is not set here.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone

import object_access
import object_collections
import object_corrections
import object_ids
import object_record_changes
import object_records

ACTOR = "action_counter_correct"
THRESHOLD_KEY = "counter.refund_approval_threshold_cents"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _evidence(base, collection, relevant, *, access):
    """Every row of ``collection``: what was billed, paid, refunded and
    credited is the ceiling this correction may not pass, so it is read
    whole (a require rule must not make it smaller), and the correction is
    refused when a rule hides any ``relevant`` row from the caller."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


def _threshold(base, *, access):
    try:
        # access: box configuration
        settings = object_records.read_collection_records("app_settings", base_dir=base)
    except object_collections.CollectionNotFoundError:
        settings = []
    for row in settings:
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
    staff = object_corrections.staff_refusal(access, "action_counter_correct", doing="correct a sale here")
    if staff:
        return staff
    settle = text(request.get("settle") or "refund")
    if settle not in ("refund", "credit_note"):
        return {"status": 400, "error": "settle is refund or credit_note."}
    # Every correction after payment gives money or credit back, which is a
    # manager's (the owner's decision B3b, 2026-12-06): the credit note is
    # applied by an invoice_credits row and a refund is a refunds row, so
    # the caller's ROLE must be one that may create each (role:manager,
    # role:owner). Asked before anything is read, with enforcement on; off,
    # the threshold and approvals below decide as before.
    refusal = object_corrections.money_back_refusal(
        access, ("invoice_credits", "refunds") if settle == "refund" else ("invoice_credits",),
        enforced=object_access.enforcement_enabled(),
        doing="gives a refund or a credit note")
    if refusal:
        return refusal
    line_id = text(request.get("order_line_id"))
    line = access.get("order_lines", line_id) if line_id else None
    if line is None:
        return {"status": 404, "error": f"No order line {line_id or '(none given)'}."}
    order = access.get("orders", text(line.get("order_id")))
    if order is None:
        return {"status": 404, "error": "No order for that line."}
    # access: reason codes are shop configuration every staff role reads
    reasons = access.fenced("correction_reasons", object_records.read_collection_records("correction_reasons", base_dir=base))
    reason, why = object_corrections.find_reason(reasons, request.get("reason_code"), settle)
    if reason is None:
        return {"status": 422, "error": why}
    quantity = text(request.get("quantity") or "1")

    invoices = _evidence(base, "invoices",
                         lambda inv: bool(object_corrections.bills_for_order(order, [inv])),
                         access=access)
    bill_ids = {text(b.get("id")) for b in object_corrections.bills_for_order(order, invoices)}
    bills = [b for b in object_corrections.bills_for_order(order, invoices)
             if access.can("read", "invoices", b)]
    payments = _evidence(base, "payments", lambda p: text(p.get("invoice_id")) in bill_ids,
                         access=access)
    payment_ids = {text(p.get("id")) for p in payments if text(p.get("invoice_id")) in bill_ids}
    paid_bills = [b for b in bills
                  if object_corrections.received_cents([b.get("id")], payments) > 0]
    if not paid_bills:
        return {"status": 409,
                "error": ("Nothing has been paid on this sale, so there is nothing to correct "
                          "after payment: void the item instead (action_counter_void).")}
    bill = paid_bills[0]
    invoice_lines = _evidence(base, "invoice_lines",
                              lambda row: text(row.get("order_line_id")) == line_id
                              or text(row.get("invoice_id")) in bill_ids, access=access)
    # The credit notes already raised against this line count toward its ceiling.
    access.refuse_if_fenced("invoices", [
        inv for inv in invoices if text(inv.get("id")) in {
            text(row.get("invoice_id")) for row in invoice_lines
            if text(row.get("order_line_id")) == line_id}])
    refunds = _evidence(base, "refunds",
                        lambda r: text(r.get("order_line_id")) == line_id
                        or text(r.get("payment_id")) in payment_ids, access=access)
    billing = next((row for row in invoice_lines
                    if text(row.get("order_line_id")) == line_id
                    and text(row.get("invoice_id")) == text(bill.get("id"))
                    and access.can("read", "invoice_lines", row)), None)
    already = object_corrections.corrected_quantity(
        line_id, refunds=refunds, invoices=invoices, invoice_lines=invoice_lines)
    refusal = object_corrections.ceiling_refusal(line, quantity, already)
    if refusal:
        return {"status": 409, "error": refusal}
    # Every correction after payment is a credit note (the owner's decision
    # of 2026-11-30: a debt is cancelled only by a credit note); a refund
    # is that credit note plus the money back. Priced as the bill priced
    # the line, at its stamped rate.
    credit_note_id = object_ids.new_uuid4()
    documents = object_corrections.credit_note_documents(
        bill=bill, order=order, line=line, billing=billing, quantity=quantity,
        reason_code=text(reason.get("code")), reason_label=text(reason.get("label")),
        approved_by="", note=text(request.get("note"))[:300],
        today=date.today().isoformat(), credit_note_id=credit_note_id,
        line_id=object_ids.new_uuid4(), credit_id=object_ids.new_uuid4())
    amount = object_corrections.cents(documents[0]["total_cents"])
    if amount <= 0:
        return {"status": 409, "error": "Those units were charged nothing; there is nothing to give back."}

    # Approval.
    who = access.user_id
    approval = None
    may_approve = access.can("create", "counter_approvals", None)
    needs = (not may_approve) and (amount > _threshold(base, access=access)
                                   or object_corrections.truthy(reason.get("needs_manager")))
    approved_by = who if may_approve else ""
    if needs:
        approval_id = text(request.get("approval_id"))
        if not approval_id:
            return {"status": 403, "approval_required": True, "amount_cents": amount,
                    "error": (f"A correction of {amount} needs a manager's approval (the shop's "
                              f"limit without one is {_threshold(base, access=access)}"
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
    header, credit_line, credit = documents
    header["approved_by"] = approved_by
    # A refund needs one payment with that much left to give back; found
    # before anything is written, so a refund that cannot be paid out does
    # not leave a credit note behind.
    payment = None
    if settle == "refund":
        payment = _refundable_payment(bill, payments, amount, refunds)
        if payment is None:
            return {"status": 409,
                    "error": (f"No single payment on this bill has {amount} left to give back; "
                              f"nothing was recorded.")}
    record_id = object_ids.new_uuid4() if settle == "refund" else credit_note_id
    used_for = f"{'refunds' if settle == 'refund' else 'invoices'}/{record_id}"
    # Every row this correction writes is asked of the caller's require
    # rules before the first is written: a refusal half-way would leave a
    # credit note without its refund, or the approval spent.
    refund_row = (_refund_row(record_id, bill, payment, line, billing, quantity, amount, reason,
                              _reason_text(reason, note), approval, approved_by, today, credit_note_id)
                  if settle == "refund" else None)
    if not (access.within_requires("create", "invoices", header)
            and access.within_requires("create", "invoice_lines", credit_line)
            and access.within_requires("create", "invoice_credits", credit)
            and (refund_row is None or access.within_requires("create", "refunds", refund_row))):
        raise object_records.RowRefusedError(
            "A required condition refuses a row this correction would write. Nothing was recorded.")
    if approval is not None:
        try:
            # access: system write after access check above (access.get on the approval)
            object_records.update_collection_record(
                "counter_approvals", approval["id"], {"used_at": now, "used_for": used_for},
                base_dir=base, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(approval), row_check=access.row_check("update", "counter_approvals"))
        except object_access.MUST_ESCAPE:
            raise
        except Exception as exc:  # noqa: BLE001
            return {"status": 409, "error": f"That approval could not be spent ({str(exc)[:160]}); "
                                            f"it may have just been used. Nothing was recorded."}

    try:
        result = _credit_note(base, header, credit_line, credit, actor, access=access)
    except Exception as exc:  # noqa: BLE001
        if approval is not None:
            try:
                # access: claim clear (same row and field this request claimed)
                object_records.update_collection_record(
                    "counter_approvals", approval["id"], {"used_at": "", "used_for": ""},
                    base_dir=base, actor=actor, preserve_read_only=True)
            except Exception:
                pass
        if isinstance(exc, object_access.MUST_ESCAPE):
            raise
        status = getattr(exc, "status", None)
        return {"status": status if isinstance(status, int) and 400 <= status < 600 else 409,
                "error": f"Nothing was recorded: {str(exc)[:240]}"}
    if settle == "refund":
        try:
            result.update(_refund(base, refund_row, actor, access=access))
        except object_access.MUST_ESCAPE:
            raise
        except Exception as exc:  # noqa: BLE001
            # The credit note stands (the debt is cancelled) and the money did
            # not go back: the invoice reads credit_owed, which is true, and
            # the answer says so rather than claiming a refund.
            return {"status": 409, "credit_note_id": credit_note_id,
                    "error": (f"The credit note {header['number']} was issued, but the refund "
                              f"could not be recorded ({str(exc)[:200]}). The invoice now shows "
                              f"credit owed to the customer; record the refund once the cause "
                              f"is fixed.")}
    out = {"status": 200, "ok": True, "settle": settle, "amount_cents": amount,
           "order_line_id": line_id, "quantity": quantity, "reason_code": text(reason.get("code")),
           "approved_by": approved_by, **result}
    if object_corrections.cents(bill.get("tax_cents")) and not object_corrections.cents(
            credit_line.get("tax_rate_bps")):
        out["note"] = ("The bill's tax was worked out over the whole sale and no rate was "
                       "stamped on this line, so none of it was given back with the line.")
    return out


def _refundable_payment(bill, payments, amount, refunds):
    text = object_corrections.text
    for payment in payments:
        if (text(payment.get("invoice_id")) != text(bill.get("id"))
                or text(payment.get("status") or "received") != "received"):
            continue
        given = sum(object_corrections.cents(r.get("amount_cents")) for r in refunds
                    if text(r.get("payment_id")) == text(payment.get("id")))
        if object_corrections.cents(payment.get("amount_cents")) - given >= amount:
            return payment
    return None


def _reason_text(reason, note):
    return f"{object_corrections.text(reason.get('label'))}" + (f": {note}" if note else "")


def _refund_row(record_id, bill, payment, line, billing, quantity, amount, reason,
                reason_text, approval, approved_by, today, credit_note_id):
    """The money back for the credit note: a refunds row citing the line
    (for the record) and the credit note (whose line is what counts against
    what was sold)."""
    text = object_corrections.text
    row = {"id": record_id, "payment_id": payment["id"], "invoice_id": text(bill.get("id")),
           "amount_cents": str(amount), "reason": reason_text, "refunded_on": today,
           "order_line_id": text(line.get("id")), "quantity": quantity,
           "reason_code": text(reason.get("code")), "approved_by": approved_by,
           "credit_note_id": credit_note_id,
           "owner_id": text(payment.get("owner_id"))}
    if billing:
        row["invoice_line_id"] = text(billing.get("id"))
    if approval is not None:
        row["approval_id"] = text(approval.get("id"))
    return row


def _refund(base, row, actor, *, access):
    """Record the refund row built by _refund_row."""
    # access: system write after access check above (the caller read the order and its bill)
    stored = object_records.create_collection_record("refunds", row, base_dir=base, actor=actor, row_check=access.row_check("create", "refunds"))
    return {"refund_id": stored["id"], "payment_id": row["payment_id"]}


def _credit_note(base, header, credit_line, credit, actor, *, access):
    """Issue the credit note and apply it, in that order. The rows are
    object_corrections.credit_note_documents', shared with the void."""
    record_id = header["id"]
    # access: system write after access check above (the caller read the order and its bill)
    object_records.create_collection_record("invoices", header, base_dir=base, actor=actor, row_check=access.row_check("create", "invoices"))
    try:
        # access: system write after access check above (the credit note this call just raised)
        object_records.create_collection_record("invoice_lines", credit_line, base_dir=base,
                                                actor=actor, preserve_read_only=True, row_check=access.row_check("create", "invoice_lines"))
    except Exception:
        # The ceiling refused inside the lock (a racing correction took the
        # last unit): the header must not stand alone as an empty credit.
        # No row check: a refusal here would leave the empty credit note
        # standing, and the header was judged when this request wrote it.
        # access: rollback of this request's own write: header
        object_records.update_collection_record("invoices", header["id"], {"status": "void"},
                                                base_dir=base, actor=actor)
        raise
    # Applied in the same act that issues it, as the exchange applies a
    # credit note it sends: the bill owes this much less, and the credit
    # note itself is not money anybody owes.
    try:
        # access: system write after access check above (applying the credit note this call just raised to the bill the caller read)
        object_records.create_collection_record("invoice_credits", credit, base_dir=base,
                                                actor=actor, row_check=access.row_check("create", "invoice_credits"))
    except Exception:
        # A credit note that reduces nothing is the bug this exists to stop:
        # take back the header (its line stays as the record, at a void note).
        # No row check, as above: the void undoes this request's own header.
        # access: rollback of this request's own write: header
        object_records.update_collection_record("invoices", header["id"], {"status": "void"},
                                                base_dir=base, actor=actor)
        raise
    return {"credit_note_id": record_id, "number": header["number"],
            "invoice_credit_id": credit["id"]}
def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"{_t(request.get('settle')) or 'refund'} of {_t(request.get('quantity')) or '1'} ({_t(request.get('reason_code'))})" + (f": {_t(request.get('note'))}" if _t(request.get("note")) else "")):
        return _post(request)
