"""Which bookings still hold a pickup slot: pure, no I/O, no clock.

A pickup slot's `orders_taken` is a COUNTER: action_checkout adds one as
each order books the window, and nothing ever took one off. So an order
raised at checkout and never paid -- the shopper closed the tab at the pay
link -- held its place for good, and a café's 6pm filled up with people
who were never coming. A simulated café run found it: one unpaid checkout
and the window refused every later shopper.

**A hold lapses; the count is derived, not edited.** What a window has
room for is `orders_taken` minus the bookings whose hold has lapsed, and a
booking's hold lapses when its order is

- still a `draft` -- the shop has not confirmed it, which is what the
  payment does (system_shop_fulfillment) -- AND nothing has been paid
  against its invoice (a received payment, or an invoice already paid or
  part-paid), AND it was raised more than `pickup.hold_minutes` ago; or
- `cancelled`, which never gave its place back either.

The stored counter is left alone. It is still the record of every booking
the window took -- including the ones somebody types in by hand for a
phone order, which no order row explains -- and the races test in
tests/test_commerce_action_races.py still holds on it. What changed is
what the gate and the picker SUBTRACT from it, in one function both of
them call, so they cannot disagree about whether 6pm is full.

Why derived and not a sweeper. docs/logic-decisions.md #2 puts
time-driven STATE in the daemon, and a sweeper that decremented the
counter and stamped the order would be that. It was rejected here because
nothing about the order changes meaning when its hold lapses -- it is
still a draft order with a live pay link, and a shopper who pays at minute
45 has a perfectly good order -- so there is no transition to store, only
a count to derive (#1: totals, balances, COUNTS). And a sweeper would make
the release depend on the daemon running with croniter installed, which a
stock install does not have: a café whose holds never released because a
scheduler was off is the bug this fixes. The cost, stated: a shopper who
pays AFTER their hold lapsed and after somebody else took the place puts
the window one over capacity. That is the same visible oversell the
documented checkout race already produces, on the row it happened to.

**The same rule holds the goods.** Since 2026-11-30 an online order also
holds its lines against the shelf (object_reservations), and whether it
still does is `hold_lapsed` here -- one function for the window and the
shelf, so a shopper is never told their 6pm is gone while their basket is
still kept, or the reverse. It adds one case: an order that PAYS AT PICKUP
(orders.pay_at_pickup) is not supposed to have paid yet, so its age means
nothing; it holds until its window ends plus `pickup.grace_minutes`.

Fails closed: an order whose age cannot be read, or a box whose payments
cannot be read, keeps every hold (the caller passes paid=None) -- a window
that looks fuller than it is costs a sale, one that looks emptier than it
is costs a kitchen.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

DEFAULT_HOLD_MINUTES = 30

# pickup.grace_minutes: a pay-at-pickup order keeps its hold this long
# after its window closes (see hold_lapsed).
DEFAULT_GRACE_MINUTES = 30

# The provenance marker action_checkout writes into an order's notes for
# the window it booked: orders carry no pickup_slot_id column, and promised_at
# alone cannot tell two windows that start together at two counters apart.
_MARKER = re.compile(r"\[pickup_slots/([^\]\s]+)\]")

# Order statuses that hold no place whatever their age.
RELEASED_STATUSES = ("cancelled",)


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def hold_minutes(value: Any) -> int:
    """`pickup.hold_minutes` as a number of minutes.

    Blank or unreadable is the default. 0 (or less) means holds never
    lapse, which is how the shop behaved before -- a real choice for a
    shop that takes payment at the counter, not a broken setting.
    """
    try:
        return int(_text(value))
    except (TypeError, ValueError):
        return DEFAULT_HOLD_MINUTES


def slot_of(order: dict) -> str:
    """The slot an order booked, from its provenance marker, or ""."""
    match = _MARKER.search(_text(order.get("notes")))
    return match.group(1) if match else ""


def _utc(value: Any) -> datetime | None:
    """A stored timestamp as an aware UTC datetime, or None.

    Parsed, never compared as text: created_at is written as ...Z by the
    record store, and "+00:00" and "Z" spellings of one instant do not
    sort together (AGENTS.md). A naive value is the shop's wall clock.
    """
    text = _text(value)
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.astimezone()
    return moment.astimezone(timezone.utc)


def grace_minutes(value: Any) -> int:
    """`pickup.grace_minutes`: how long after its window CLOSES a
    pay-at-pickup order still holds its goods and its place. Blank or
    unreadable is the default; a negative number reads as 0 (the hold ends
    with the window)."""
    try:
        return max(0, int(_text(value)))
    except (TypeError, ValueError):
        return DEFAULT_GRACE_MINUTES


def pays_at_pickup(order: dict) -> bool:
    return _text(order.get("pay_at_pickup")).lower() in ("true", "1", "yes", "on")


def hold_lapsed(order: dict, *, paid_invoice_ids: set[str] | None,
                now: datetime, minutes: int,
                grace: int = DEFAULT_GRACE_MINUTES,
                slot_ends: dict[str, Any] | None = None) -> bool:
    """Has this order stopped holding what it booked -- its pickup place,
    and (object_reservations) its goods? The ONE rule both ask, so a window
    and a shelf cannot disagree about whether an order is still coming.

    - `cancelled`: lapsed, always.
    - anything but `draft`: holding. Confirmation is the payment
      (system_shop_fulfillment), so a confirmed order is paid for.
    - a draft something has been paid against: holding.
    - an unpaid draft that pays ONLINE: lapsed once it is older than
      `minutes` (pickup.hold_minutes; 0 = never). The shopper is at a pay
      link, and a pay link nobody opens for half an hour is a closed tab.
    - an unpaid draft that PAYS AT PICKUP (orders.pay_at_pickup): holding
      until its window ends plus `grace` (pickup.grace_minutes). Its money
      is not supposed to arrive before the shopper does -- "if I order
      online and drive to the store I expect it to still be there when I
      arrive" -- so the clock that matters is the window it promised, not
      its age. The window's end is the slot's `ends_at` (slot_ends, by
      slot id), else the order's own promised_at.

    Fails closed: payments that cannot be read (paid_invoice_ids None), an
    age or a window that cannot be read, all keep the hold.
    """
    status = _text(order.get("status")).lower()
    if status in RELEASED_STATUSES:
        return True
    if status != "draft" or paid_invoice_ids is None:
        return False
    if _text(order.get("invoice_id")) and _text(order.get("invoice_id")) in paid_invoice_ids:
        return False
    now_utc = _utc(now.isoformat()) or datetime.now(timezone.utc)
    if pays_at_pickup(order):
        ends = _utc((slot_ends or {}).get(slot_of(order))) or _utc(order.get("promised_at"))
        if ends is None:
            return False
        return now_utc > ends + timedelta(minutes=max(0, grace))
    if minutes <= 0:
        return False
    raised = _utc(order.get("created_at"))
    if raised is None:
        return False
    return now_utc - raised >= timedelta(minutes=minutes)


def lapsed_holds(orders: Iterable[dict], *, paid_invoice_ids: set[str] | None,
                 now: datetime, minutes: int,
                 grace: int = DEFAULT_GRACE_MINUTES,
                 slot_ends: dict[str, Any] | None = None) -> dict[str, int]:
    """{slot_id: how many of its bookings no longer hold a place}.

    `paid_invoice_ids` is every invoice something has been paid against;
    None means the payments could not be read, and then no unpaid draft
    lapses (fail closed). `now` is aware or naive local; it is compared as
    UTC. Each order is judged by hold_lapsed.
    """
    lapsed: dict[str, int] = {}
    for order in orders:
        slot_id = slot_of(order)
        if not slot_id:
            continue
        if hold_lapsed(order, paid_invoice_ids=paid_invoice_ids, now=now,
                       minutes=minutes, grace=grace, slot_ends=slot_ends):
            lapsed[slot_id] = lapsed.get(slot_id, 0) + 1
    return lapsed


def ends_by_slot(slots: Iterable[dict] | None) -> dict[str, str]:
    """{slot_id: ends_at} for hold_lapsed's pay-at-pickup rule."""
    return {_text(slot.get("id")): _text(slot.get("ends_at"))
            for slot in slots or () if _text(slot.get("id"))}


def paid_invoice_ids(invoices: Iterable[dict] | None,
                     payments: Iterable[dict] | None) -> set[str] | None:
    """The invoices something has been paid against, or None if unknown.

    The payment rows are the evidence and are summed first (AGENTS.md: a
    gate sums the evidence rather than reading the cache); an invoice whose
    own status already says paid or part-paid counts too, so a payment
    recorded somewhere this does not read still keeps its order's place.
    """
    if payments is None:
        return None
    paid = {_text(row.get("invoice_id")) for row in payments
            if _text(row.get("status") or "received") == "received"
            and _text(row.get("invoice_id"))}
    for invoice in invoices or ():
        if _text(invoice.get("status")) in ("paid", "partial"):
            paid.add(_text(invoice.get("id")))
    return paid


def orders_holding(slot: dict, lapsed: dict[str, int]) -> int:
    """How many orders this window is really holding: the stored count less
    its lapsed bookings, never below zero."""
    try:
        taken = int(_text(slot.get("orders_taken")) or 0)
    except ValueError:
        taken = 0
    return max(0, taken - lapsed.get(_text(slot.get("id")), 0))


def with_live_count(slots: Iterable[dict], lapsed: dict[str, int]) -> list[dict]:
    """Copies of these slots whose orders_taken is the live count, for a
    gate or a picker to judge by. Copies, never the rows themselves: the
    stored counter is not written here."""
    return [{**slot, "orders_taken": str(orders_holding(slot, lapsed))}
            for slot in slots]
