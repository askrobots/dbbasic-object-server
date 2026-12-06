"""A sale that has been rung up is corrected by a new record, never rewritten.

**What was wrong (Corner Cup, a Haiku simulation of a counter café,
2026-11-30).** A paid soup was turned into a salad by editing the order line
and, separately, the invoice line. Nothing linked the two edits, nothing
asked why, nobody approved, and the documents drifted: the order said
salad, the invoice said paid with 150 still "due". Deleting a line of an
unpaid order left the invoice billing it. Doctrine #3 (money never mutates;
it moves) and #5 (state freezes fields) both said this could not happen;
neither was enforced for lines, because a line's state lives on its parent
and on the payments against the parent.

**The rule, in three states of the bill that covers a line:**

- *Not issued* (no invoice, or only a draft or a voided one): the order is
  still being written. Anything goes, as before.
- *Issued, nothing received*: the priced facts of a line (what, how many,
  at what price) change only by a VOID -- quantity to zero with a reason
  code, on the order line and the invoice line together, done by
  app-counter's action_counter_void. A line is never deleted: the row and
  its reason are the record of what happened.
- *Money received*: nothing priced changes, by anybody. A correction is a
  new record citing the original line -- a line refund, a credit note, a
  goodwill record or a remake -- so "what was charged" stays true and "what
  we gave back, and why" is its own fact. The only line that may still be
  added is a zero-priced one (a remake's new kitchen ticket line), which
  changes nobody's money.

The verdict is a locked check on order_lines and on invoice_lines (lock
`ledger`, shared with payments and refunds), so it holds for every writer
-- HTTP, actions, handlers, imports -- and a payment landing at the same
instant as an edit cannot slip between the read and the write. Pure
functions here, no I/O; the two package objects read the rows and ask.

How an invoice's status reads after a refund or a credit is the owner's
decision of 2026-11-30, written down in money_status below: an issued
invoice's total never changes, a debt is cancelled only by a credit note,
and the status follows the money. So an issued invoice line is never voided
in place either: an item comes off an issued bill by a credit note citing
it (credit_note_documents), and only the order line is voided. A void
restates the ORDER only by the amounts stamped on the voided line itself,
and refuses where the tax was computed over the whole document (see
void_restatement).
"""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

import object_permissions

# What a line says was sold. A kitchen note (order_lines.line_note) is an
# instruction, not a term of the sale, and stays editable. unit_code (what
# the quantity counts, UN/ECE Rec 20, app-exchange) is a term of the sale:
# ten kilograms and ten bags are different sales, so it freezes with the
# quantity. A partner's line id (order_lines.partner_line_id) is a
# reference, not a term, and stays writable.
ORDER_LINE_PRICED = ("order_id", "product_id", "description", "quantity", "unit_code",
                     "unit_price_cents", "modifier_cents", "discount_bps",
                     "line_discount_cents", "line_total_cents", "tax_rate_bps",
                     "line_tax_cents")
INVOICE_LINE_PRICED = ("invoice_id", "order_line_id", "description", "quantity", "unit_code",
                       "unit_price_cents", "discount_bps", "line_discount_cents",
                       "line_total_cents", "tax_rate_bps", "line_tax_cents")
VOID_FIELDS = ("voided_at", "void_reason_code", "voided_by")

# Frozen once the bill is ISSUED (and not yet paid): the inputs that decide
# what is owed. Narrower than the paid set on purpose. A description and
# the derived amounts (line_total_cents, line_tax_cents) stay writable
# while nothing has been paid, because the totals handlers restate the
# derived amounts and how they round is an owner decision not yet made
# (tests/test_findings_handlers.py M1, M2, M18 hold it as strict xfails
# that edit a description and let the fold restate). Freezing them here
# would change that behaviour as a side effect rather than as a decision.
ORDER_LINE_INPUTS = ("order_id", "product_id", "quantity", "unit_code", "unit_price_cents",
                     "modifier_cents", "discount_bps", "tax_rate_bps")
INVOICE_LINE_INPUTS = ("invoice_id", "order_line_id", "quantity", "unit_code", "unit_price_cents",
                       "discount_bps", "tax_rate_bps")

# The fields a void writes, besides VOID_FIELDS: the line's amounts go to
# zero. Everything else priced must be unchanged by a void.
VOID_ZEROED = ("quantity", "line_total_cents", "line_tax_cents", "line_discount_cents")

NOT_ISSUED = frozenset({"", "draft", "void"})


def text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def cents(value: Any) -> int:
    try:
        return int(Decimal(text(value) or "0"))
    except (InvalidOperation, ValueError):
        return 0


def qty(value: Any) -> Decimal:
    try:
        return Decimal(text(value) or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def fmt_qty(value: Decimal) -> str:
    return format(value.normalize(), "f") if value else "0"


def is_bill(invoice: Mapping[str, Any] | None) -> bool:
    """An invoice proper (not a quote or a credit note)."""
    return bool(invoice) and text(invoice.get("doc_type") or "invoice") == "invoice"


def issued(invoice: Mapping[str, Any] | None) -> bool:
    return is_bill(invoice) and text(invoice.get("status")).lower() not in NOT_ISSUED


def received_cents(invoice_ids: Iterable[str], payments: Iterable[Mapping[str, Any]]) -> int:
    """Money that arrived against these invoices: received payments, before
    refunds. A refund corrects a paid bill; it does not un-pay it."""
    wanted = {text(i) for i in invoice_ids if text(i)}
    return sum(cents(p.get("amount_cents")) for p in payments
               if text(p.get("invoice_id")) in wanted
               and text(p.get("status") or "received") == "received")


def bills_for_order(order: Mapping[str, Any] | None,
                    invoices: Iterable[Mapping[str, Any]]) -> list[dict]:
    """The invoices billing this order: those raised from it
    (source_order_id) and the one it names (orders.invoice_id)."""
    if not order:
        return []
    order_id = text(order.get("id"))
    named = text(order.get("invoice_id"))
    return [dict(inv) for inv in invoices if is_bill(inv)
            and (text(inv.get("source_order_id")) == order_id
                 or (named and text(inv.get("id")) == named))]


def _changed(existing: Mapping[str, Any], record: Mapping[str, Any],
             fields: Iterable[str]) -> list[str]:
    return [f for f in fields if text(existing.get(f)) != text(record.get(f))]


def is_void(existing: Mapping[str, Any], record: Mapping[str, Any], inputs: Iterable[str]) -> bool:
    """Is this update exactly a void: a line not yet voided, now carrying a
    reason code and a time, its quantity and amounts zero, no other input
    changed?"""
    if text(existing.get("voided_at")):
        return False
    if not (text(record.get("void_reason_code")) and text(record.get("voided_at"))):
        return False
    if qty(record.get("quantity")) != 0:
        return False
    for field in VOID_ZEROED:
        if text(record.get(field)) not in ("", "0"):
            return False
    others = [f for f in inputs if f not in VOID_ZEROED]
    return not _changed(existing, record, others)


def zero_priced(record: Mapping[str, Any]) -> bool:
    return (cents(record.get("unit_price_cents")) == 0
            and cents(record.get("modifier_cents")) == 0)


def line_refusal(*, kind: str, action: str, existing: Mapping[str, Any] | None,
                 record: Mapping[str, Any], issued_bill: bool, received: int) -> str | None:
    """Why this write to an order line (kind "order") or invoice line
    (kind "invoice") may not land, or None.

    issued_bill: the line's bill is issued (not draft, not void).
    received: money received against it, in minor units.
    """
    priced = ORDER_LINE_PRICED if kind == "order" else INVOICE_LINE_PRICED
    inputs = ORDER_LINE_INPUTS if kind == "order" else INVOICE_LINE_INPUTS
    what = "order" if kind == "order" else "invoice"
    after_payment = (f"This {what} has been paid, so its lines are not changed in "
                     f"place. Correct it with a new record that cites the line: a "
                     f"line refund or credit note (action_counter_correct), goodwill, "
                     f"or a remake.")
    if action == "create":
        if received > 0 and not zero_priced(record) and kind == "order":
            return after_payment
        if received > 0 and kind == "invoice":
            return after_payment
        # Adding a line while nothing is paid stays allowed on both
        # documents: checkout raises its invoice as sent and then writes the
        # lines, and an operator may raise the bill before the order's lines.
        return None
    if action == "delete":
        if received > 0:
            return after_payment
        if issued_bill:
            return (f"This {what}'s bill has been issued, so a line is never deleted: "
                    f"void it with a reason (action_counter_void), which removes it "
                    f"from the order and the invoice together and keeps the record.")
        return None
    existing = existing or {}
    touched = _changed(existing, record, (*priced, *VOID_FIELDS))
    if not touched:
        return None
    if text(existing.get("voided_at")) and _changed(existing, record, (*inputs, *VOID_FIELDS)):
        return "This line was voided; a voided line is not changed again."
    if received > 0:
        return after_payment
    touched = _changed(existing, record, (*inputs, *VOID_FIELDS))
    if touched and issued_bill and kind == "invoice":
        # An issued invoice's total never changes (the owner's decision of
        # 2026-11-30): an item comes off it by a credit note citing the
        # line, which action_counter_void issues. Only an order line is
        # voided in place; a draft invoice is still being written.
        return (f"This invoice has been issued, so its total never changes: a line comes off "
                f"it by a credit note citing the line (action_counter_void issues one), not "
                f"by an edit. Changed: {', '.join(touched)}.")
    if touched and issued_bill and not is_void(existing, record, inputs):
        return (f"This {what}'s bill has been issued, so what a line sold and for how "
                f"much changes only by a void with a reason (action_counter_void), "
                f"which keeps the order and its invoice in step. Changed: "
                f"{', '.join(touched)}.")
    return None


# --- status follows the money (decision 1, owner, 2026-11-30) ----------------------
#
# An issued invoice's total never changes. What it still owes moves only by
# money (payments, refunds, bounces) and by credit notes, and its status is
# read off those facts every time one of them moves:
#
#   owed     = total - credited          (a credit note cancels debt)
#   net_paid = received - refunded       (a refund gives money back; it
#                                         cancels no debt on its own)
#   balance  = owed - net_paid           (invoices.balance_due_cents)
#
# "Refund this sale" is therefore a credit note AND a refund: the credit
# cancels what was owed, the refund returns the money, and the invoice reads
# `refunded` with nothing due. A refund with no credit note leaves the debt
# standing (a payment returned in error), so the invoice reopens -- as does a
# bounced or deleted payment -- and the aging pass duns it again.
#
# The states this decides, and nothing else (draft and void are a person's):
#   paid         balance 0, something was paid
#   partial      something paid, something still owed
#   sent         nothing paid, something owed (aging turns it overdue)
#   overdue      kept while anything is still owed and it was overdue
#   credit_owed  balance below 0: the shop owes the customer (a credit
#                note on a paid bill before the money goes back, or an
#                overpayment)
#   refunded     the debt was credited away and the money given back
#   credited     the debt was credited away and nothing was ever paid

MONEY_STATES = frozenset({"sent", "partial", "overdue", "paid", "credit_owed",
                          "refunded", "credited"})


def money_status(current: Any, *, total: Any, received: Any, refunded: Any,
                 credited: Any) -> str:
    """The status an issued invoice reads from its money, or `current`
    unchanged for a status that is not the money's to move (draft, void, a
    quote, a credit note's own row)."""
    current = text(current).lower()
    if current not in MONEY_STATES:
        return current
    total, received = cents(total), cents(received)
    refunded, credited = cents(refunded), cents(credited)
    owed = total - credited
    net_paid = received - refunded
    balance = owed - net_paid
    if balance < 0:
        return "credit_owed"
    if credited > 0 and owed <= 0:
        return "refunded" if received > 0 else "credited"
    if balance == 0:
        if net_paid > 0:
            return "paid"
        return "credited" if credited > 0 else current
    if net_paid > 0:
        return "overdue" if current == "overdue" else "partial"
    return "overdue" if current == "overdue" else "sent"


# --- reason codes ---------------------------------------------------------------

ACTS = ("void", "refund", "credit_note", "goodwill", "remake", "waste")
TRUE = ("true", "1", "yes", "on")


def truthy(value: Any) -> bool:
    return text(value).lower() in TRUE


def find_reason(reasons: Iterable[Mapping[str, Any]], code: str, act: str) -> tuple[dict | None, str]:
    """(the correction_reasons row, "") or (None, why). The codes are data
    (app-counter's correction_reasons), so the refusal lists what may be
    cited instead of a schema enum doing it."""
    code = text(code)
    usable = []
    found = None
    for row in reasons:
        acts = {a.strip() for a in text(row.get("applies_to")).split(",") if a.strip()}
        if not truthy(row.get("active") or "true") or act not in acts:
            continue
        usable.append(text(row.get("code")))
        if text(row.get("code")) == code:
            found = dict(row)
    if found is not None:
        return found, ""
    listed = ", ".join(sorted(usable)) or "none are configured"
    if not code:
        return None, f"A reason code is required for a {act.replace('_', ' ')}: {listed}."
    return None, (f"'{code}' is not a reason a {act.replace('_', ' ')} may cite. "
                  f"Use one of: {listed} (a manager adds codes in correction_reasons).")


# --- a void restates a document by exactly the voided line ---------------------


class VoidRefused(Exception):
    """The void cannot be applied without deciding something that is the
    owner's to decide (tax basis, a discount's basis)."""


def void_restatement(document: Mapping[str, Any], line: Mapping[str, Any],
                     siblings: Iterable[Mapping[str, Any]] = (), *,
                     billed: Mapping[str, Any] | None = None,
                     billed_siblings: Iterable[Mapping[str, Any]] = ()) -> dict[str, str]:
    """The total fields an ORDER takes when `line` is voided, by subtracting
    exactly what the line itself stamped -- never by re-folding the document,
    because a fold must not replace a value it cannot reproduce (AGENTS.md).

    `billed` is the issued invoice line that billed this order line, when
    there is one: its stamped rate and share of the tax (decision 2,
    2026-11-30) say what tax the item carried, so a void of a checkout sale
    whose tax was computed over the whole bill takes off exactly that.
    `billed_siblings` are that invoice's other lines.

    Refuses (VoidRefused) where the answer is still an open owner decision:
    - the document carries tax and neither the line nor the invoice line
      billing it states a rate (an order with document-level tax and no
      issued invoice): how much of the tax was this line's is not recorded;
    - the sale carries a basket discount (orders.discount_cents, or a
      negative discount line on the invoice): whether it shrinks with the
      basket, and by how much, is not decided.
    `siblings` are the document's other lines (a discount line is negative).
    """
    billed_siblings = list(billed_siblings) + list(siblings)
    states_rate = cents(line.get("tax_rate_bps")) > 0
    line_total = cents(line.get("line_total_cents"))
    line_tax = cents(line.get("line_tax_cents")) if states_rate else 0
    if billed is not None and cents(billed.get("tax_rate_bps")) > 0:
        # Decision 2 (2026-11-30): the rate and the line's share of the
        # tax are stamped on the invoice line at issue, so the tax this
        # item carried is recorded -- on the line that billed it -- and
        # comes off with it, never recomputed.
        states_rate = True
        line_tax = cents(billed.get("line_tax_cents"))
    if cents(document.get("discount_cents")) > 0 or any(
            cents(row.get("unit_price_cents")) < 0 or cents(row.get("line_total_cents")) < 0
            for row in billed_siblings):
        raise VoidRefused(
            "This bill carries a discount worked out over the whole basket, and whether "
            "it shrinks when an item is removed is a decision the shop owner has not made "
            "yet; nothing was voided.")
    if not states_rate and cents(document.get("tax_cents")) != 0:
        raise VoidRefused(
            "This sale's tax was worked out over the whole bill, not per line, so how "
            "much of it this item carried is not recorded. Restating the tax when a line "
            "is removed is a decision the shop owner has not made yet (tax basis and "
            "rounding); nothing was voided. Refund the line after payment instead, or "
            "ask the owner to decide.")
    return {
        "subtotal_cents": str(cents(document.get("subtotal_cents")) - line_total),
        "tax_cents": str(cents(document.get("tax_cents")) - line_tax),
        "total_cents": str(cents(document.get("total_cents")) - line_total - line_tax),
    }


def voided(line: Mapping[str, Any], *, when: str, reason_code: str, by: str,
           fields: Iterable[str]) -> dict[str, str]:
    """The changes that void a line: quantity and amounts to zero, the
    reason, the time and the person. Only fields the schema declares."""
    have = set(fields)
    out = {"quantity": "0", "voided_at": when, "void_reason_code": reason_code, "voided_by": by}
    for field in ("line_total_cents", "line_tax_cents", "line_discount_cents"):
        if field in have and text(line.get(field)) not in ("",):
            out[field] = "0"
    return {k: v for k, v in out.items() if k in have}


# --- goods leave the shelf at the counter ------------------------------------------


def counter_marker(order_id: str, line_id: str) -> str:
    """The provenance a move carries when it takes an order line's goods off
    the shelf with no shipment (a counter hand-over, a remake's waste).
    object_reservations.moved_by_line reads it, so a hold becomes the move
    and a shipment later finds the line already moved."""
    return f"orders/{text(order_id)}:line/{text(line_id)}"


COUNTER_METHODS = ("counter", "pickup")


def to_move(lines: Iterable[Mapping[str, Any]], moved: Mapping[str, Decimal],
            tracked: Mapping[str, bool]) -> list[tuple[dict, Decimal]]:
    """[(line, quantity still to leave the shelf)] for a hand-over: each
    line of a tracked product, less what has already moved for it (by a
    shipment, an earlier hand-over or a remake's waste). Voided lines are
    quantity zero and move nothing."""
    out = []
    for line in lines:
        product_id = text(line.get("product_id"))
        if not product_id or not tracked.get(product_id):
            continue
        rest = qty(line.get("quantity")) - moved.get(text(line.get("id")), Decimal("0"))
        if rest > 0:
            out.append((dict(line), rest))
    return out


# --- the waste log ------------------------------------------------------------------

WASTE_DESTINATIONS = ("trash", "compost", "animal_feed", "donation", "rendering", "digester")


def weight_cost(weight_grams: Any, cost_per_kg_cents: Any) -> int | None:
    """grams x cost per kg / 1000, rounded half up, in whole cents. None when
    there is no cost per kilo to estimate with -- unknown, not zero."""
    from decimal import ROUND_HALF_UP
    per_kg = text(cost_per_kg_cents)
    if not per_kg:
        return None
    try:
        grams = Decimal(text(weight_grams) or "0")
        value = grams * Decimal(int(per_kg)) / Decimal(1000)
    except (InvalidOperation, ValueError):
        return None
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def count_cost(quantity: Any, unit_cost_cents: Any) -> int | None:
    from decimal import ROUND_HALF_UP
    if not text(unit_cost_cents):
        return None
    return int((qty(quantity) * cents(unit_cost_cents)).to_integral_value(rounding=ROUND_HALF_UP))


def licence_warning(*, needs_licence: Any, licence_number: Any, expires_on: Any, today: str) -> str:
    """Record and warn, never decide: the sentence a waste row carries when
    a licence is marked needed and none is given, or it has expired."""
    if not truthy(needs_licence):
        return ""
    if not text(licence_number):
        return ("Marked as needing a licence or registration, and none was recorded. Check "
                "what this destination needs where you are before the waste goes.")
    expires = text(expires_on)[:10]
    if expires and expires < text(today)[:10]:
        return (f"The licence recorded ({text(licence_number)}) expired on {expires}. Check it "
                f"is renewed before the waste goes.")
    return ""


# --- corrections after payment cite the line, and never exceed it ----------------


def corrected_quantity(order_line_id: str, *, refunds: Iterable[Mapping[str, Any]],
                       invoices: Iterable[Mapping[str, Any]],
                       invoice_lines: Iterable[Mapping[str, Any]],
                       exclude_refund_id: str = "",
                       exclude_invoice_line_id: str = "") -> Decimal:
    """How much of an order line has already been corrected: the quantity
    of refunds citing it plus the quantity on credit-note lines citing it
    (credit notes not voided). A refund and a credit note for the same unit
    are the same correction made twice."""
    order_line_id = text(order_line_id)
    total = Decimal("0")
    for row in refunds:
        if text(row.get("credit_note_id")):
            # Money back for a credit note: the credit note's line is the
            # correction and is counted below; the refund only pays it out.
            continue
        if (text(row.get("order_line_id")) == order_line_id
                and text(row.get("id")) != text(exclude_refund_id)):
            total += qty(row.get("quantity"))
    credit_notes = {text(inv.get("id")) for inv in invoices
                    if text(inv.get("doc_type")) == "credit_note"
                    and text(inv.get("status")).lower() != "void"}
    for row in invoice_lines:
        if (text(row.get("order_line_id")) == order_line_id
                and text(row.get("invoice_id")) in credit_notes
                and text(row.get("id")) != text(exclude_invoice_line_id)):
            total += qty(row.get("quantity"))
    return total


def ceiling_refusal(order_line: Mapping[str, Any] | None, wanted: Any, already: Decimal) -> str | None:
    """A correction of `wanted` units of a line that already had `already`
    corrected: refused when it is not a positive quantity or would correct
    more than was sold."""
    if order_line is None:
        return "The order line this correction cites does not exist."
    want = qty(wanted)
    if want <= 0:
        return "A correction that cites a line says how many of it (a quantity above zero)."
    sold = qty(order_line.get("quantity"))
    if already + want > sold:
        return (f"{text(order_line.get('description')) or 'This line'} sold "
                f"{fmt_qty(sold)}; {fmt_qty(already)} already corrected, so "
                f"{fmt_qty(want)} more would correct more than was sold.")
    return None


def correction_amount(order_line: Mapping[str, Any], quantity: Any) -> int:
    """What `quantity` units of a line were charged, priced the way the
    line was (object_lines.line_amounts: modifier, line discount, the
    line's own tax), the same rule app-returns refunds by. Tax the
    document computed over the whole bill is not apportioned here: that is
    the owner's open tax-basis decision, so a line correction gives back
    the line's net plus only the tax the line itself states."""
    import object_lines
    amounts = object_lines.line_amounts({**dict(order_line), "quantity": text(quantity)})
    return amounts["line_total_cents"] + amounts["line_tax_cents"]


def credit_note_documents(*, bill: Mapping[str, Any], order: Mapping[str, Any],
                          line: Mapping[str, Any], billing: Mapping[str, Any] | None,
                          quantity: Any, reason_code: str, reason_label: str,
                          approved_by: str, note: str, today: str, credit_note_id: str,
                          line_id: str, credit_id: str) -> tuple[dict, dict, dict]:
    """(header, line, applied credit): the three rows that issue a credit
    note for `quantity` of an order line against its issued bill and apply
    it at once (one credit-note model: an invoice_credits row, source
    counter). Shared by action_counter_correct (after payment) and
    action_counter_void (issued, unpaid: an issued invoice's total never
    changes, so an item comes off it by a credit note).

    Priced the way the line was billed: the invoice line's own stamped
    rate when there is one (tax is never recalculated after issue), its
    unit price, modifier and discount. The amount is the credit line's net
    plus its tax (object_lines.line_amounts)."""
    import object_lines
    source = dict(billing or line)
    credit_line = {"id": line_id, "invoice_id": credit_note_id,
                   "description": f"Credit: {text(line.get('description'))}",
                   "quantity": text(quantity),
                   "unit_price_cents": str(cents(line.get("unit_price_cents"))
                                           + cents(line.get("modifier_cents"))),
                   "order_line_id": text(line.get("id")),
                   "owner_id": text(bill.get("owner_id"))}
    if billing:
        credit_line["credits_line_id"] = text(billing.get("id"))
        credit_line["unit_price_cents"] = text(billing.get("unit_price_cents")) \
            or credit_line["unit_price_cents"]
    # unit_code: what the quantity counts (app-exchange's units on lines),
    # so one bag credited is sent as one bag, not as one "one".
    for field in ("unit_code", "discount_bps", "tax_rate_bps"):
        value = text(source.get(field)) or text(line.get(field))
        if value:
            credit_line[field] = value
    amounts = object_lines.line_amounts(credit_line)
    if billing and qty(quantity) == qty(billing.get("quantity")) and text(
            billing.get("line_tax_cents")) and cents(billing.get("tax_rate_bps")):
        # The whole line back: exactly what it was stamped with at issue,
        # its share of the document's tax included (decision 2). Part of a
        # line is priced at the original rate, rounded half-up on its own.
        amounts = {**amounts, "line_total_cents": cents(billing.get("line_total_cents")),
                   "line_tax_cents": cents(billing.get("line_tax_cents"))}
    credit_line["line_total_cents"] = str(amounts["line_total_cents"])
    credit_line["line_tax_cents"] = str(amounts["line_tax_cents"])
    amount = amounts["line_total_cents"] + amounts["line_tax_cents"]
    header = {"id": credit_note_id, "doc_type": "credit_note",
              "number": f"CN-{text(bill.get('number'))}-{credit_note_id[:6].upper()}",
              "customer_id": text(bill.get("customer_id")),
              "customer_name": text(bill.get("customer_name")) or "Customer",
              "customer_email": text(bill.get("customer_email")),
              "currency": text(bill.get("currency")) or "USD",
              "status": "sent", "issue_date": today,
              "subtotal_cents": str(amounts["line_total_cents"]),
              "tax_cents": str(amounts["line_tax_cents"]), "total_cents": str(amount),
              "source_order_id": text(order.get("id")),
              "credits_invoice_id": text(bill.get("id")),
              "reason_code": reason_code, "approved_by": approved_by,
              "notes": (f"Credits {text(bill.get('number'))}: {text(line.get('description'))} "
                        f"x {text(quantity)} ({reason_label})" + (f". {note}" if note else "")),
              "owner_id": text(bill.get("owner_id"))}
    credit = {"id": credit_id, "credit_note_id": credit_note_id,
              "invoice_id": text(bill.get("id")), "amount_cents": str(amount),
              "applied_on": today, "source": "counter",
              "owner_id": text(bill.get("owner_id"))}
    return header, credit_line, credit


def approval_refusal(approval: Mapping[str, Any] | None, *, kind: str, order_line_id: str,
                     amount: int, caller: str) -> str | None:
    """Does this counter_approvals row approve this correction?"""
    if approval is None:
        return "That approval does not exist."
    if text(approval.get("used_at")):
        return "That approval has already been used."
    if text(approval.get("kind")) not in (kind, "correction"):
        return f"That approval is for a {text(approval.get('kind'))}, not a {kind.replace('_', ' ')}."
    if not text(approval.get("order_line_id")):
        # No blanket approvals: the schema refuses one at creation, and one
        # written before that (or below the record API) is not honoured.
        return "That approval does not name the item it approves."
    if text(approval.get("order_line_id")) != text(order_line_id):
        return "That approval is for a different item."
    if cents(approval.get("max_amount_cents")) < amount:
        return (f"That approval covers up to {cents(approval.get('max_amount_cents'))}; this "
                f"correction is {amount}.")
    if text(approval.get("owner_id")) == text(caller):
        return "An approval is given by somebody other than the person asking for it."
    return None


def waste_approval_refusal(approval: Mapping[str, Any] | None, *, product_id: str,
                           quantity: Decimal, caller: str) -> str | None:
    """Does this counter_approvals row approve writing off this much of
    this product? Only a waste approval naming the product, for at least
    the quantity, unused, from somebody else; a correction approval does
    not cover waste."""
    if approval is None:
        return "That approval does not exist."
    if text(approval.get("used_at")):
        return "That approval has already been used."
    if text(approval.get("kind")) != "waste":
        return f"That approval is for a {text(approval.get('kind'))}, not waste."
    if not text(approval.get("product_id")):
        return "That approval does not name the item it approves."
    if text(approval.get("product_id")) != text(product_id):
        return "That approval is for a different item."
    if qty(approval.get("max_quantity")) < quantity:
        return (f"That approval covers up to {fmt_qty(qty(approval.get('max_quantity')))}; this "
                f"waste is {fmt_qty(quantity)}.")
    if text(approval.get("owner_id")) == text(caller):
        return "An approval is given by somebody other than the person asking for it."
    return None


# --- who may run a counter action ----------------------------------------------------
#
# The counter actions write payments, refunds, credit notes and stock moves
# that point at records the caller may only read, while those rows' relations
# declare `requires update`. That is deliberate: the action is the grant
# (docs/permissions-model.md "Pointing at a record you may not act on"), so
# the action, not the relation check, has to say who it is for. The server
# asks the execute rule only with enforcement on; with it off, every
# signed-in user reached every counter action (a plain user recorded waste
# with a stock move and paid an invoice they owned). So each action asks
# itself, from the rules that already name its roles.


def staff_refusal(access: Any, object_id: str, *, doing: str) -> dict | None:
    """None when the caller may run ``object_id`` by role, else a 403 answer.

    Asked of the installed policy, but only of its role grants: the rules
    that give a role execute on this object (app-counter's permissions name
    them), an admin, and every deny. A public or registered grant, the
    access mode and the owner fallback do not count, so this holds whatever
    the server's enforcement setting and the box's access mode are. An
    unreadable policy refuses.
    """
    if role_grants(access, "execute", object_id=object_id):
        return None
    return {"status": 403, "error": f"Only the shop's staff {doing}."}


# --- who may give money or credit back (the owner's decision B3b, 2026-12-06) ------
#
# A cashier takes payments and makes same-sale corrections; voids, refunds
# and credits are a manager's. Until 0.10.0 of app-counter every counter
# action that wrote a credit note, an invoice_credits row or a refund asked
# only that the caller could READ the bill and run the action, so a cashier
# gave back money up to the shop's threshold (and, with a manager's
# approval, above it) on any sale, of any day. Each money row is now asked
# the question the records API would ask of that row: does a ROLE grant let
# the caller create it? (role:manager, and role:owner above it, hold create
# on refunds and invoice_credits; the cashier and shift lead read them.)
# The one exception is the same-sale correction, below.


def same_sale(order: Mapping[str, Any] | None, *, today: str, received: int) -> bool:
    """Is a correction to this sale a SAME-SALE correction, the one a
    cashier makes alone?

    Defined as: the sale has taken no money (``received`` is 0 across its
    bills) AND it was rung up today -- the order's ``created_at``, read in
    the server's local date, is ``today``, the server's date (the same
    clock checkout stamps ``order_date`` from, so a sale rung up late in
    the evening is not "yesterday" in UTC). That is the sale still in hand
    at the till: the customer changed their mind or the cashier rang the
    wrong item before paying. Anything else is not the same sale: an unpaid
    tab or pay-at-pickup order from another day, and every sale once money
    has been received on it (a correction then is a refund or a credit
    note, action_counter_correct).

    ``created_at`` and not ``order_date``: the server stamps ``created_at``
    on create and the record API cannot write it (orders schema,
    ``read_only``), while ``order_date`` is an ordinary field the order's
    owner may edit -- a customer who moved an old tab's ``order_date`` to
    today would have made it a sale a cashier may void alone (the B3
    security review, LOW 1).

    An order with no readable ``created_at`` is not judged to be today's:
    the answer must not lean towards the cashier when the sale cannot say
    when it was made.
    """
    if order is None or received > 0:
        return False
    when = created_on(order.get("created_at"))
    return bool(when) and when == text(today)[:10]


def created_on(value: Any) -> str:
    """The server-local date (YYYY-MM-DD) of a stored ``created_at``, or ""
    when it cannot be read. A full timestamp is stored in UTC
    (object_records._apply_auto_created_at; one with no offset is read as
    UTC) and is turned into the server's local date; a bare date is taken
    as it is."""
    raw = text(value)
    if not raw:
        return ""
    if len(raw) == 10:
        try:
            return date.fromisoformat(raw).isoformat()
        except ValueError:
            return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone().date().isoformat()


def money_back_refusal(access: Any, collections: Iterable[str], *, enforced: bool,
                       doing: str) -> dict | None:
    """None when the caller may write every money row in ``collections``
    (refunds, invoice_credits) by ROLE, else a 403 answer naming what is
    needed.

    ``enforced`` is the server's permission enforcement setting
    (object_access.enforcement_enabled, passed in so this module keeps no
    I/O): with enforcement off nothing here refuses, and the counter
    behaves exactly as it did before this decision (the staff check, the
    shop's threshold and approvals). This is a permission decision, not a
    data-correctness one, so an unenforced box is not changed by it.
    """
    if not enforced:
        return None
    if getattr(access, "is_admin", False):
        return None
    missing = [name for name in collections if not role_grants(access, "create", collection=name)]
    if not missing:
        return None
    return {"status": 403, "manager_required": True,
            "error": (f"Only a manager {doing}: voids after the sale, refunds and credits "
                      f"need a role that may create {' and '.join(missing)} (role:manager). "
                      f"A cashier takes payments and corrects the sale in hand before it "
                      f"is paid. Nothing was changed.")}


def role_grants(access: Any, action: str, *, object_id: str | None = None,
                collection: str | None = None,
                record: Mapping[str, Any] | None = None) -> bool:
    """Does a ROLE grant (or admin) allow the caller ``action`` here?

    The question staff_refusal asks, for any action: only the installed
    rules whose principal is a role, plus every deny and require, under role-based
    mode. A registered or public grant, an owner-row grant and the owner
    fallback do not count, so "this cashier owns the row" never reads as
    "this cashier holds the role that may act on every row". Signed-out
    callers and an unreadable policy get False.
    """
    policy = getattr(access, "policy", None)
    if policy is None or not getattr(access, "signed_in", False):
        return False
    # The owner fallback is switched off for this one question: a row the
    # caller owns is not a role grant.
    no_fallback = object_permissions.PermissionRule(
        effect="deny", actions=frozenset({action.lower()}),
        principal=object_permissions.OWNER_FALLBACK,
        collection=collection, object_id=object_id,
        reason="role grants only")
    by_role = dataclasses.replace(
        policy, access_mode="role_based",
        rules=tuple(rule for rule in policy.rules
                    if rule.effect in ("deny", "require") or rule.principal.startswith("role:"))
        + (no_fallback,))
    try:
        decision = object_permissions.check_permission(
            access.subject, action, policy=by_role, object_id=object_id,
            collection=collection, record=record)
    except (TypeError, ValueError):
        return False
    return bool(decision.allowed)


def denied_by_rule(access: Any, action: str, collection: str, record: Mapping[str, Any]) -> bool:
    """Does an explicit deny rule (or a require the record does not meet)
    refuse the caller ``action`` on this record?

    For a role-granted action that reads a record under its own authority
    rather than as the caller: the caller's grants do not decide, but a
    deny the box wrote for them still wins. Only the deny rules are asked
    (an admin passes, as with every rule); an unreadable policy refuses.
    ``action`` is read or execute: the deny-only policy allows those by
    its access mode, so any other action would read as denied.
    """
    if action not in object_permissions.PUBLIC_READ_ACTIONS:
        raise ValueError(f"denied_by_rule asks read or execute, not {action!r}")
    policy = getattr(access, "policy", None)
    if policy is None:
        return True
    # The restrictive rules: denies, and require rules (a row outside a
    # require's fence is refused to the caller as surely as a denied one).
    denies_only = dataclasses.replace(
        policy, access_mode="public",
        rules=tuple(rule for rule in policy.rules if rule.effect in ("deny", "require")))
    try:
        decision = object_permissions.check_permission(
            access.subject, action, policy=denies_only, collection=collection, record=record)
    except (TypeError, ValueError):
        return True
    return not decision.allowed
