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

Owner decisions this deliberately does NOT make (tests/test_findings_handlers
holds them as strict xfails): how an invoice's status reads after a refund,
and how tax is restated when a line changes. A void restates totals only by
the amounts stamped on the voided line itself, and refuses where the tax was
computed over the whole document (see void_refusal).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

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
    if touched and issued_bill and not is_void(existing, record, inputs):
        return (f"This {what}'s bill has been issued, so what a line sold and for how "
                f"much changes only by a void with a reason (action_counter_void), "
                f"which keeps the order and its invoice in step. Changed: "
                f"{', '.join(touched)}.")
    return None
