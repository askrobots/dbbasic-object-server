"""Available to promise: on hand less what live online orders are holding.

**The owner's decision (2026-11-30).** "If I order online and drive to the
damn store I expect it to still be there when I arrive, otherwise the
inventory should have a flag to not allow pick reservations, because
sometimes you'd have a special only upon entry and they have a line inside
the store or outside, or even had people a number ticket so they don't have
line jumpers." So an online order RESERVES: from checkout, what it ordered
is held against the shelf, and the next shopper is promised only what is
left. The flag half is products.in_store_only: goods that are never put in
an online basket nor held for anybody online, because the people in the
shop (queueing, or holding a numbered ticket) come first. `online_refusal`
is the one sentence every door gives for it, and for the optional
products.online_max_per_order.

**What was wrong.** action_checkout's stock gate summed stock_moves and
subtracted nothing, and stock moves only when money arrives
(system_shop_fulfillment -> a shipment -> system_order_fulfillment). So
every unpaid order was invisible to the next one: a simulated race sold one
unit to two orders and three units to ten -- and not only under a race;
sequential checkouts did it too, since none of them moved anything.

**There is no reservation ledger, and there must not be one.** The holds
ARE the order lines. An order that reserves (orders.reserves_stock, stamped
by checkout) holds each line's quantity less what has already moved for it:

    held(line) = quantity - moved(line)            while the order is live

`moved(line)` is read off the sale moves themselves --
system_order_fulfillment stamps each one `shipments/{id}:line/{shipment
line id}`, and the shipment line names its order line -- so the instant
the goods leave the shelf the hold becomes the move, and nothing is counted
twice or not at all. Not "the order says shipped": the status is derived
AFTER the move is written, and a hold released on the status would spend
the gap between the two double-counted, or a move that failed to write
would release a hold the shelf never paid.

A live order is a sale (not dropship: those goods never touch our shelf)
whose status is one of RESERVING_STATUSES and whose hold has not lapsed.
Lapse is object_pickup.hold_lapsed, the same function that decides whether
the order still holds a pickup place, so a window and a shelf cannot
disagree about whether somebody is coming:

- cancelled releases at once;
- an unpaid draft paying online lapses after pickup.hold_minutes (default
  30; 0 = never) -- the shopper abandoned the pay link;
- an unpaid draft paying AT PICKUP holds until its window ends plus
  pickup.grace_minutes (default 30) -- it is not supposed to have paid yet;
- a paid or confirmed order holds until its goods move;
- shipped, delivered, collected and the rest hold nothing.

**Derived, not swept**, for object_pickup's reasons (docs/logic-decisions.md
#2 vs #1): a lapsed hold changes no record's meaning -- the order is still a
draft with a live pay link -- so there is no transition to store, only a
count; and a sweeper would make releasing stock depend on a daemon with
croniter installed, which a stock install does not have. The cost, stated:
a shopper who pays after their hold lapsed and after somebody else took the
goods drives the level one under. That is a visible, refundable oversell on
one row, where before it was every order.

**Back-office orders do not reserve.** Only orders checkout stamps with
reserves_stock count and are gated. An order an operator types is the
operator's own judgement about their own shelf, it was never gated, and
counting every confirmed back-office order (some shops never ship them
through this box) would show "sold out" online for goods on the shelf.

The atomic half -- check-and-hold under concurrency -- is the locked check
on order_lines (app-orders system_stock_hold.LOCKED_CHECK, lock "stock"):
every write to any collection this fold reads takes that lock, so the
check's read and the line's write are one step for every writer.

Pure functions first (no I/O, no clock); `read_holds` at the bottom is the
one fold over stored rows that the checkout gate, the locked check and the
storefront all call, so they cannot disagree about what is available -- the
same placement object_stock makes for the level itself.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

import object_pickup

# An order in one of these, unless its hold lapsed, still owes the shelf
# whatever has not moved for it yet. The rest (shipped, delivered,
# collected, received, cancelled) hold nothing: their goods have left, or
# never will.
RESERVING_STATUSES = frozenset({"draft", "confirmed", "processing", "partial",
                                "preparing", "ready"})

# The product types that sit on a shelf and can run out -- the rule
# action_checkout, site_shop and object_stock's callers already share.
STOCKED_TYPES = ("physical", "asset", "")

# system_order_fulfillment's per-line provenance marker on a sale move.
_MOVE_MARKER = re.compile(r"shipments/[^:\s]+:line/([^\s\]]+)")

# app-counter's marker on a move that took an ORDER LINE's goods off the
# shelf with no shipment: a counter or pickup hand-over, or the waste move
# of a remade item (object_corrections.counter_marker). It names the order
# line itself, so the move's own quantity is what moved for that line.
# Corner Cup found counter sales never moved stock at all unless the shop
# had auto_fulfill, shop.stock_location and a shipment; a hand-over is the
# moment the goods leave, and the hold becomes this move the same way it
# becomes a shipment's -- read off the move, never off the status.
_COUNTER_MARKER = re.compile(r"(?<![\w/])orders/[^:\s]+:line/([^\s\]]+)")

_TRUE = ("true", "1", "yes", "on")


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _qty(value: Any) -> Decimal:
    try:
        return Decimal(_text(value) or "0")
    except (InvalidOperation, ValueError):
        return Decimal("0")


def reserves(order: dict) -> bool:
    """Does this order hold stock at all (whatever its status)?"""
    return (_text(order.get("reserves_stock")).lower() in _TRUE
            and _text(order.get("doc_type") or "sale") == "sale"
            and _text(order.get("fulfillment_source")) != "dropship")


def tracked(product: dict | None) -> bool:
    """Is this a thing on a shelf that can run out?"""
    return product is not None and _text(product.get("product_type")) in STOCKED_TYPES


def in_store_only(product: dict | None) -> bool:
    """products.in_store_only: never put in an online basket, never held
    for an online order. The counter sells it."""
    return bool(product) and _text(product.get("in_store_only")).lower() in _TRUE


def shown_online(product: dict | None) -> bool:
    """Does the online shop list this product? Always, unless it is in
    store only AND the shop chose not to show it (products.show_online)."""
    if not in_store_only(product):
        return True
    return _text(product.get("show_online") or "true").lower() in _TRUE


def online_cap(product: dict | None) -> Decimal | None:
    """products.online_max_per_order, or None for no limit (blank or 0)."""
    cap = _qty((product or {}).get("online_max_per_order"))
    return cap if cap > 0 else None


def online_refusal(product: dict | None, wanted: Any) -> str:
    """Why an online basket or order cannot take `wanted` of this product,
    or "". The one sentence the basket, checkout and the locked check all
    give, so a shopper hears the same refusal from every door."""
    if not product:
        return ""
    name = _text(product.get("name")) or _text(product.get("id"))
    if in_store_only(product):
        return (f"{name} is sold in the shop only: it cannot be ordered or "
                f"reserved online. Come in to buy it.")
    cap = online_cap(product)
    if cap is not None and _qty(wanted) > cap:
        return (f"{name} is limited to {format(cap.normalize(), 'f')} per "
                f"online order.")
    return ""


DEFAULT_LOW_STOCK = 3


def promise(available: Any, *, low: int = DEFAULT_LOW_STOCK) -> dict:
    """What a storefront may say about a shelf: {"state", "left"}.

    `state` is "sold_out" (nothing can be promised), "low" (1..low left,
    and `left` says how many) or "in_stock" (`left` is None). Said from
    AVAILABLE, never on hand: a page that says "3 in stock" while three
    unpaid orders hold them sends a shopper into a refusal at checkout.

    And never more than that. The number is shown only when it is small
    (shop.low_stock_threshold, default 3; 0 = never a number), because it
    is the one thing other customers' orders leak into this page: an exact
    count on every product page would let anybody watch it fall and read
    off what the shop is selling, and to whom by timing. Nothing about
    WHICH orders hold what is ever returned.
    """
    left = _qty(available)
    if left <= 0:
        return {"state": "sold_out", "left": 0}
    if low > 0 and left <= low:
        whole = int(left) if left == left.to_integral_value() else left
        return {"state": "low", "left": whole}
    return {"state": "in_stock", "left": None}


def low_stock_threshold(base_dir: Path | str) -> int:
    """shop.low_stock_threshold as a whole number; blank or unreadable is
    the default, negative is 0."""
    rows = _rows("app_settings", base_dir, required=False) or []
    for row in rows:
        if _text(row.get("key")) == "shop.low_stock_threshold" and _text(row.get("value")):
            try:
                return max(0, int(_text(row.get("value"))))
            except ValueError:
                break
    return DEFAULT_LOW_STOCK


def moved_by_line(moves: Iterable[dict], shipment_lines: Iterable[dict]) -> dict[str, Decimal]:
    """{order_line_id: quantity whose move off the shelf has been written}:
    shipment lines whose sale move carries their marker, plus moves that
    name the order line directly (a counter hand-over, a remake's waste)."""
    moved_lines = set()
    out: dict[str, Decimal] = {}
    for move in moves:
        reference = _text(move.get("reference"))
        for match in _MOVE_MARKER.finditer(reference):
            moved_lines.add(match.group(1))
        for match in _COUNTER_MARKER.finditer(reference):
            key = match.group(1)
            out[key] = out.get(key, Decimal("0")) + _qty(move.get("quantity"))
    for line in shipment_lines:
        if _text(line.get("id")) in moved_lines and _text(line.get("order_line_id")):
            key = _text(line.get("order_line_id"))
            out[key] = out.get(key, Decimal("0")) + _qty(line.get("quantity"))
    return out


def live(order: dict, *, paid_invoice_ids: set[str] | None, now: datetime,
         minutes: int, grace: int, slot_ends: dict[str, Any] | None) -> bool:
    """Does this order hold its goods right now?"""
    if not reserves(order):
        return False
    if _text(order.get("status") or "draft").lower() not in RESERVING_STATUSES:
        return False
    return not object_pickup.hold_lapsed(
        order, paid_invoice_ids=paid_invoice_ids, now=now, minutes=minutes,
        grace=grace, slot_ends=slot_ends)


def held_by_product(orders: Iterable[dict], order_lines: Iterable[dict], *,
                    moved: dict[str, Decimal], paid_invoice_ids: set[str] | None,
                    now: datetime, minutes: int, grace: int,
                    slot_ends: dict[str, Any] | None = None,
                    exclude_line_ids: Iterable[str] = ()) -> dict[str, Decimal]:
    """{product_id: quantity live orders are holding}. Never negative per
    line: a line that moved more than it ordered holds nothing, it does not
    give stock back."""
    holding = {_text(order.get("id")) for order in orders
               if live(order, paid_invoice_ids=paid_invoice_ids, now=now,
                       minutes=minutes, grace=grace, slot_ends=slot_ends)}
    skip = {_text(line_id) for line_id in exclude_line_ids}
    held: dict[str, Decimal] = {}
    for line in order_lines:
        line_id = _text(line.get("id"))
        product_id = _text(line.get("product_id"))
        if (not product_id or line_id in skip
                or _text(line.get("order_id")) not in holding):
            continue
        rest = _qty(line.get("quantity")) - moved.get(line_id, Decimal("0"))
        if rest > 0:
            held[product_id] = held.get(product_id, Decimal("0")) + rest
    return held


# --- the one fold over stored rows ---------------------------------------------


class HoldsUnreadable(Exception):
    """Orders or their lines could not be read: what is held is unknown,
    which is not "nothing is held"."""


def _rows(collection: str, base_dir: Path | str, *, required: bool):
    import object_collections
    import object_records
    try:
        return object_records.read_collection_records(collection, base_dir=base_dir)
    except (object_collections.CollectionNotFoundError, LookupError):
        return []                      # not installed: a fact, not a failure
    except Exception as exc:
        if required:
            raise HoldsUnreadable(f"{collection}: {str(exc)[:120]}") from exc
        return None


def settings(base_dir: Path | str) -> tuple[int, int]:
    """(pickup.hold_minutes, pickup.grace_minutes) as minutes."""
    rows = _rows("app_settings", base_dir, required=False) or []
    values = {_text(row.get("key")): _text(row.get("value")) for row in rows}
    return (object_pickup.hold_minutes(values.get("pickup.hold_minutes", "")),
            object_pickup.grace_minutes(values.get("pickup.grace_minutes", "")))


def read_holds(base_dir: Path | str, *, now: datetime | None = None,
               exclude_line_ids: Iterable[str] = ()) -> dict[str, Decimal]:
    """{product_id: held} from the stored rows.

    Raises HoldsUnreadable when orders, lines or the stock log cannot be
    read (a gate must refuse, a page must say nothing). Payments or
    invoices that cannot be read lapse nothing (object_pickup's fail-closed
    rule: a shelf that looks emptier than it is costs a sale, one that
    looks fuller costs the customer who drove there).
    """
    now = now or datetime.now().astimezone()
    orders = _rows("orders", base_dir, required=True)
    lines = _rows("order_lines", base_dir, required=True)
    if not orders or not lines:
        return {}
    moves = _rows("stock_moves", base_dir, required=True)
    shipment_lines = _rows("shipment_lines", base_dir, required=True)
    invoices = _rows("invoices", base_dir, required=False)
    payments = _rows("payments", base_dir, required=False)
    paid = (None if invoices is None or payments is None
            else object_pickup.paid_invoice_ids(invoices, payments))
    slots = _rows("pickup_slots", base_dir, required=False) or []
    minutes, grace = settings(base_dir)
    return held_by_product(
        orders, lines, moved=moved_by_line(moves, shipment_lines),
        paid_invoice_ids=paid, now=now, minutes=minutes, grace=grace,
        slot_ends=object_pickup.ends_by_slot(slots),
        exclude_line_ids=exclude_line_ids)
