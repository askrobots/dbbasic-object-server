"""action_counter_void -- take an item off an unpaid sale, with a reason,
from the order and its invoice together.

POST {"order_line_id": "...", "reason_code": "customer_error", "note": "..."}

**What was wrong (Corner Cup, a Haiku simulation of a counter cafe).** A
cashier removing an item deleted the order line; the invoice kept billing
it, because nothing linked the two documents and nothing asked why. After
payment the same staff edited lines in place on each document separately.

**What a void is.** The order line goes to quantity zero with voided_at,
void_reason_code and voided_by stamped; the row stays, so the receipt
history still shows what was rung up and why it came off, and the order's
totals are restated by exactly what the voided line stamped
(object_corrections.void_restatement), never by re-folding the order.

An ISSUED invoice is not restated: its total never changes (the owner's
decision of 2026-11-30). Each invoice line billing the item is credited by
a credit note citing it (object_corrections.credit_note_documents, the
same rows action_counter_correct writes), applied at once, so the invoice
owes exactly that much less and still shows what was billed. This used to
zero the invoice line and lower the invoice's total in place.

The locked check settled_line accepts the order line's void while nothing
has been paid, and nothing once money has arrived: a paid sale is corrected
by action_counter_correct, citing the line.

**Who.** A cashier may void an unpaid line of the sale in hand -- a
SAME-SALE correction: nothing received and the order rung up today, by
its server-set created_at in the server's local date, never by the
order_date its owner may edit (object_corrections.same_sale). Any other void (an unpaid sale of another
day) is a manager's: with permission enforcement on, the caller's role
must be one that may create invoice_credits, which is how its credit note
is applied (the owner's decision B3b, 2026-12-06; app-counter 0.10.0).
Before 0.10.0 any cashier voided any unpaid line, whatever its day. The
execute grant is still cashier, shift lead, manager, owner. The caller must be able to read the order through
the permission engine; the writes are this object's, made in process, and
attributed to the caller (actor "action_counter_void:<user>").

**What it refuses, and why it does not guess.** A reason code that
correction_reasons does not list for voids (data, so a shop adds its own); a
line already voided; a paid bill; an issued bill with no invoice line linked
to this order line (raised before checkout stamped the link -- voiding one
document alone is the bug this exists to stop); and the two owner decisions
object_corrections names: tax computed over the whole document, and a
basket discount. Each refusal writes nothing.

**Order of writes.** Every check runs first. The invoice lines are voided
before the order line (the bill is what a customer pays from), each write a
compare-and-set on the row as read; if a later write fails the answer says
exactly which documents were changed, rather than claiming success.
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
import object_schemas

ACTOR = "action_counter_void"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _fields(base, collection):
    try:
        schema = object_schemas.get_schema(collection, base_dir=base)
    except Exception:
        return set()
    return {f.get("name") for f in schema.get("fields") or []}


def _evidence(base, collection, relevant, *, access):
    """Every row of ``collection``: whether the sale was paid or sent, which
    invoice lines bill the item and what the order is restated to are the
    gates of a void, so they are read whole (a require rule must not make
    them smaller), and the void is refused when a rule hides any
    ``relevant`` row from the caller."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to void an item."}
    staff = object_corrections.staff_refusal(access, "action_counter_void", doing="void an item here")
    if staff:
        return staff
    line_id = text(request.get("order_line_id"))
    if not line_id:
        return {"status": 400, "error": "order_line_id is required."}
    line = access.get("order_lines", line_id)
    if line is None:
        return {"status": 404, "error": f"No order line {line_id}."}
    order = access.get("orders", text(line.get("order_id")))
    if order is None:
        return {"status": 404, "error": f"No order for line {line_id}."}
    if text(line.get("voided_at")):
        return {"status": 409, "error": "That item was already voided.",
                "voided_at": line.get("voided_at"),
                "void_reason_code": line.get("void_reason_code")}

    # access: reason codes are shop configuration every staff role reads
    reasons = access.fenced("correction_reasons", object_records.read_collection_records("correction_reasons", base_dir=base))
    reason, why = object_corrections.find_reason(reasons, request.get("reason_code"), "void")
    if reason is None:
        return {"status": 422, "error": why}

    every_invoice = _evidence(base, "invoices",
                              lambda inv: bool(object_corrections.bills_for_order(order, [inv])),
                              access=access)
    bill_ids = {text(inv.get("id")) for inv in object_corrections.bills_for_order(order, every_invoice)}
    invoices = [inv for inv in object_corrections.bills_for_order(order, every_invoice)
                if access.can("read", "invoices", inv)]
    payments = _evidence(base, "payments", lambda p: text(p.get("invoice_id")) in bill_ids,
                         access=access)
    received = object_corrections.received_cents([i.get("id") for i in invoices], payments)
    if received > 0:
        return {"status": 409,
                "error": ("This sale has been paid, so an item is not voided. Correct it with "
                          "a line refund or credit note citing the item "
                          "(action_counter_correct)."),
                "received_cents": received}
    # A cashier corrects the sale in hand; any other void is a manager's
    # (the owner's decision B3b, 2026-12-06). The same-sale test is
    # object_corrections.same_sale: unpaid and rung up today. Outside it,
    # the void's credit note is applied by an invoice_credits row, so the
    # caller's role must be one that may create those (role:manager), with
    # enforcement on; with it off, the counter behaves as before.
    if not object_corrections.same_sale(order, today=date.today().isoformat(),
                                        received=received):
        refusal = object_corrections.money_back_refusal(
            access, ("invoice_credits",), enforced=object_access.enforcement_enabled(),
            doing="voids an item off a sale that is not the one in hand (not today's)")
        if refusal:
            return refusal
    issued = [inv for inv in invoices if object_corrections.issued(inv)]
    # An invoice already sent to a trading partner's box (app-exchange) is in
    # their books as it was signed; restating ours alone would make the two
    # sets of books disagree. The exchange corrects a sent document with a
    # new one -- a credit note citing the line -- never a second copy.
    outbox = _evidence(base, "exchange_outbox",
                       lambda row: text(row.get("source_record_id")) in bill_ids, access=access)
    sent = sorted({text(row.get("partner_domain")) for row in outbox
                   if text(row.get("source_collection")) == "invoices"
                   and text(row.get("source_record_id")) in {text(i.get("id")) for i in issued}
                   and text(row.get("document_type")) == "invoice"})
    if sent:
        return {"status": 409,
                "error": (f"This invoice was sent to {', '.join(sent)} through the exchange, so "
                          f"voiding a line here would leave their books billing it. Nothing was "
                          f"voided; issue a credit note citing the item instead."),
                "sent_to": sent}
    all_invoice_lines = _evidence(base, "invoice_lines",
                                  lambda row: text(row.get("order_line_id")) == line_id
                                  or text(row.get("invoice_id")) in bill_ids, access=access)
    billing = [row for row in all_invoice_lines
               if text(row.get("order_line_id")) == line_id
               and text(row.get("invoice_id")) in {text(i.get("id")) for i in issued}
               and access.can("read", "invoice_lines", row)]
    billed_invoices = {text(row.get("invoice_id")) for row in billing}
    unlinked = [text(inv.get("id")) for inv in issued if text(inv.get("id")) not in billed_invoices]
    if unlinked:
        return {"status": 409,
                "error": ("This order's invoice has no line linked to this item (it was raised "
                          "before invoice lines named the order line they bill), so voiding the "
                          "order alone would leave the invoice billing it. Nothing was voided; "
                          "void the invoice and raise a new one."),
                "invoice_ids": unlinked}

    # The restatements, decided before anything is written. The ORDER is
    # restated by exactly the voided line; an issued INVOICE is not
    # restated at all -- its total never changes (the owner's decision of
    # 2026-11-30) -- so each invoice line billing this item is credited by a
    # credit note applied at once, and the invoice owes that much less.
    order_lines = [row for row in _evidence(
                       base, "order_lines",
                       lambda row: text(row.get("order_id")) == text(order.get("id")), access=access)
                   if text(row.get("order_id")) == text(order.get("id"))]
    billed = billing[0] if billing else None
    billed_siblings = [row for row in all_invoice_lines
                       if billed is not None
                       and text(row.get("invoice_id")) == text(billed.get("invoice_id"))
                       and text(row.get("id")) != text(billed.get("id"))]
    try:
        order_changes = object_corrections.void_restatement(
            order, line, [row for row in order_lines if text(row.get("id")) != line_id],
            billed=billed, billed_siblings=billed_siblings)
    except object_corrections.VoidRefused as exc:
        return {"status": 409, "error": str(exc)}

    who = access.user_id
    when = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    actor = f"{ACTOR}:{who}"
    reason_code = text(reason.get("code"))
    note = text(request.get("note"))[:300]
    credits = []
    for row in billing:
        invoice = next(i for i in issued if text(i.get("id")) == text(row.get("invoice_id")))
        credits.append(object_corrections.credit_note_documents(
            bill=invoice, order=order, line=line, billing=row, quantity=row.get("quantity"),
            reason_code=reason_code, reason_label=text(reason.get("label")),
            approved_by=who, note=note, today=when[:10],
            credit_note_id=object_ids.new_uuid4(), line_id=object_ids.new_uuid4(),
            credit_id=object_ids.new_uuid4()))
    voided_line = object_corrections.voided(line, when=when, reason_code=reason_code, by=who,
                                            fields=_fields(base, "order_lines"))
    # Every row the void writes is asked of the caller's require rules
    # before the first is written, so a refusal never stops it part way.
    if not (all(access.within_requires("create", "invoices", header)
                and access.within_requires("create", "invoice_lines", credit_line)
                and access.within_requires("create", "invoice_credits", credit)
                for header, credit_line, credit in credits)
            and access.within_requires("update", "order_lines", {**line, **voided_line})
            and access.within_requires("update", "orders", {**order, **order_changes})):
        raise object_records.RowRefusedError(
            "A required condition refuses a row this void would write. Nothing was changed.")
    done = []
    try:
        for header, credit_line, credit in credits:
            # access: system write after access check above (the caller read the invoice this credits)
            object_records.create_collection_record("invoices", header, base_dir=base, actor=actor, row_check=access.row_check("create", "invoices"))
            done.append(f"invoices/{header['id']}")
            # access: system write after access check above (the credit note this call just raised)
            object_records.create_collection_record("invoice_lines", credit_line, base_dir=base,
                                                    actor=actor, preserve_read_only=True, row_check=access.row_check("create", "invoice_lines"))
            done.append(f"invoice_lines/{credit_line['id']}")
            # access: system write after access check above (applying the credit note this call just raised)
            object_records.create_collection_record("invoice_credits", credit, base_dir=base,
                                                    actor=actor, row_check=access.row_check("create", "invoice_credits"))
            done.append(f"invoice_credits/{credit['id']}")
        # access: system write after access check above (access.get on the order line)
        object_records.update_collection_record(
            "order_lines", line_id, voided_line,
            base_dir=base, actor=actor, preserve_read_only=True,
            expected_rev=object_records.compute_record_rev(line), row_check=access.row_check("update", "order_lines"))
        done.append(f"order_lines/{line_id}")
        # access: system write after access check above (access.get on the order)
        object_records.update_collection_record(
            "orders", order["id"], order_changes, base_dir=base, actor=actor, row_check=access.row_check("update", "orders"))
        done.append(f"orders/{order['id']}")
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:  # noqa: BLE001 -- say exactly what landed
        status = getattr(exc, "status", None) or 409
        return {"status": status if isinstance(status, int) and 400 <= status < 600 else 409,
                "error": (f"The void stopped part way: {str(exc)[:200]}. "
                          + (f"Already changed: {', '.join(done)}." if done
                             else "Nothing was changed.")),
                "changed": done}
    return {"status": 200, "ok": True, "order_line_id": line_id,
            "reason_code": reason_code, "note": note, "voided_by": who, "voided_at": when,
            "invoice_line_ids": [row["id"] for row in billing],
            "credit_note_ids": [header["id"] for header, _, _ in credits],
            "credited_cents": sum(int(header["total_cents"]) for header, _, _ in credits),
            "order_totals": order_changes}
def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"void ({_t(request.get('reason_code'))})" + (f": {_t(request.get('note'))}" if _t(request.get("note")) else "")):
        return _post(request)
