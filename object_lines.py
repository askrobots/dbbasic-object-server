"""Line arithmetic: one implementation of what a document line costs.

app-orders and app-invoices each carried their own `_line_amounts`, near
enough identical that the orders one is the invoices one plus
`modifier_cents`. That duplication was survivable while the answer was
"quantity times price"; it stops being survivable the moment a discount
has to be subtracted in both, and app-shop, the cart, the emails and the
document renderer all restate the same number too.

So the math lives here, once, pure -- no I/O, no clock, testable without
a data directory, same posture as object_promotions and object_cart. The
totals handlers become callers rather than authors.

## What a discount is here, and what it is NOT

This is a LINE discount: a negotiated reduction on one row -- ex-display
stock, a trade rate, ten per cent off this item and nothing else. It is
recorded on the line and prints on the invoice beside what it reduced.

It is not a promotion. object_promotions owns those: a code somebody
types, applied to the whole basket and ROUNDED ONCE, deliberately, so
four separately-rounded lines cannot accumulate an error nobody can
reconcile against the percentage printed on the receipt. The two compose
-- a line discount changes the line, a promotion then comes off the
discounted subtotal -- and keeping them apart is what stops "10% off"
meaning two different numbers depending on which layer applied it.

## The order of operations, which is the whole specification

    gross    = round_half_up(quantity x (unit_price + modifier))
    discount = round_half_up(gross x discount_bps / 10000)
    net      = gross - discount
    tax      = round_half_up(net x tax_rate_bps / 10000)      (one line alone)

Every rounding is half-up (the owner's decisions of 2026-11-30: tax is
rounded half-up, and a division into an integer field rounds half-up).
These used to FLOOR, while object_cart rounds half-up, so the same 650
cents of postage at 8.25% was 54 at checkout and 53 when invoice_totals
restated the line, and 1.5 kg at 3.33 was 500 in the basket and 499 on the
order (findings M18). One rule now, in both places.

Three things about that order, each of which would be a bug the other way:

**Tax is charged on the DISCOUNTED amount.** A discount on goods reduces
the taxable base -- object_promotions.applies_to says the same thing for
promotions, and the two must not disagree about it. Taxing the gross
would charge a customer tax on money nobody ever asked them for.

**The discount comes off the already-rounded gross**, not off a
fractional intermediate, so a zero discount is arithmetically invisible.

**A discount can never make a line negative.** 12000 basis points is a
typo, not a refund, and a line that pays the customer is not something to
infer from a mistyped rate.

Basis points, matching `tax_rate_bps`: 1000 = 10%. A flat per-unit
reduction already has a home in `modifier_cents`, which is signed -- the
percentage is what nothing could express.

## Tax on a DOCUMENT: once per rate group (decision 2, 2026-11-30)

A document's tax is not the sum of separately rounded lines: four
fifty-cent lines at 5% owe 10c, not the 12c four rounded 2.5c come to.
The rate is STAMPED on each line when the document is issued, and the tax
is computed once per rate group -- the sum of the group's net amounts
times the rate, rounded half-up -- then shared out to the lines so that
each line says what it carries and the lines add up to the document: every
line gets the floor of its exact share, and the cents left over go one each
to the lines with the largest remainders (ties to the earlier line). That
is `allocate_tax`. A line's tax is never recalculated after issue: a
credit note uses the original rate (object_corrections), and the totals
handlers stop folding an issued document.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any

#: 100% off. Anything above this is a typo rather than an intention.
MAX_DISCOUNT_BPS = 10000


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value if value is not None else "").strip() or default)
    except (TypeError, ValueError):
        return default


def _decimal(value: Any) -> Decimal:
    text = str(value if value is not None else "").strip()
    if not text:
        return Decimal("0")
    try:
        return Decimal(text)
    except InvalidOperation:
        return Decimal("0")


def half_up(value: Decimal) -> int:
    """Round to a whole number of minor units, half away from zero."""
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def line_amounts(line: Any) -> dict:
    """Every money number one document line implies, the line taken alone.

    Returns {"gross_cents", "discount_cents", "line_total_cents",
    "line_tax_cents"}. `line_total_cents` is the NET of discount, because
    that is the number every existing caller already stores under that
    name and the number a customer is asked to pay. `line_tax_cents` is
    the line's tax rounded on its own; on a document of several lines the
    stamped share comes from allocate_tax instead.

    Reads every field with .get and a zero default, so a row written
    before any of these columns existed folds exactly as it always did.
    """
    line = line or {}
    quantity = _decimal(line.get("quantity"))
    unit_price = _decimal(line.get("unit_price_cents"))
    # A per-unit delta ("oat milk +60c"), added to the UNIT price because
    # two oat lattes are two lots of oat milk. Signed, so it is also how a
    # flat per-unit reduction is expressed.
    modifier = _decimal(line.get("modifier_cents"))

    gross_cents = half_up(quantity * (unit_price + modifier))

    discount_bps = _int(line.get("discount_bps"))
    if discount_bps < 0:
        discount_bps = 0
    if discount_bps > MAX_DISCOUNT_BPS:
        discount_bps = MAX_DISCOUNT_BPS

    discount_cents = half_up(Decimal(gross_cents * discount_bps) / 10000)
    if gross_cents < 0:
        # A negative line (a credit row) is not discountable; taking a
        # percentage off it would make the credit smaller, which is the
        # opposite of what anyone typing "10% off" means.
        discount_cents = 0
    discount_cents = min(discount_cents, max(gross_cents, 0))

    line_total_cents = gross_cents - discount_cents
    tax_rate_bps = _int(line.get("tax_rate_bps"))
    line_tax_cents = half_up(Decimal(line_total_cents * tax_rate_bps) / 10000)

    return {
        "gross_cents": gross_cents,
        "discount_cents": discount_cents,
        "line_total_cents": line_total_cents,
        "line_tax_cents": line_tax_cents,
    }


def allocate_tax(lines: Any) -> list[int]:
    """Each line's share of its document's tax, in the lines' order.

    Lines are grouped by their stamped tax_rate_bps (0 = untaxed). Each
    group's tax is round_half_up(sum of its nets x rate / 10000), once; it
    is shared out by giving every line the floor of its exact share and
    the remaining cents, one each, to the lines with the largest
    remainders (ties to the earlier line). So the shares always add up to
    the group's single rounding, and no line is ever more than a cent from
    its exact share. A negative line (a discount carrying the rate of what
    it discounts) takes a negative share."""
    lines = list(lines or ())
    nets = [line_amounts(line)["line_total_cents"] for line in lines]
    rates = [_int((line or {}).get("tax_rate_bps")) for line in lines]
    shares = [0] * len(lines)
    groups: dict[int, list[int]] = {}
    for index, rate in enumerate(rates):
        if rate > 0:
            groups.setdefault(rate, []).append(index)
    for rate, members in groups.items():
        exact = {i: Decimal(nets[i] * rate) / 10000 for i in members}
        group_tax = half_up(sum(exact.values(), Decimal(0)))
        floors = {i: int(exact[i].to_integral_value(rounding=ROUND_FLOOR)) for i in members}
        left = group_tax - sum(floors.values())
        order = sorted(members, key=lambda i: (-(exact[i] - floors[i]), i))
        for i in members:
            shares[i] = floors[i]
        for i in order[:max(left, 0)]:
            shares[i] += 1
    return shares


def totals(lines: Any) -> dict:
    """Fold many lines into document-level sums, with the tax computed
    once per rate group (allocate_tax), not summed from rounded lines.

    Kept beside the per-line math so a caller cannot fold with one rule
    and display with another -- the failure the orders handler's own
    docstring warns about, where a fold that cannot reproduce the number
    it restates quietly replaces a correct total with a smaller one.
    """
    lines = list(lines or ())
    gross = discount = subtotal = 0
    for line in lines:
        amounts = line_amounts(line)
        gross += amounts["gross_cents"]
        discount += amounts["discount_cents"]
        subtotal += amounts["line_total_cents"]
    tax = sum(allocate_tax(lines))
    return {
        "gross_cents": gross,
        "discount_cents": discount,
        "subtotal_cents": subtotal,
        "tax_cents": tax,
        "total_cents": subtotal + tax,
    }
