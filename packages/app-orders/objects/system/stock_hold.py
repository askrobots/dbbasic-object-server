"""system_stock_hold -- an online order's line is a hold, decided inside the lock.

Ships one function, LOCKED_CHECK, which order_lines.json declares as the
locked check `stock_hold` under the lock "stock". object_records calls it
for EVERY writer of an order line -- action_checkout, the API, an import --
holding that lock, and every write to a collection the verdict reads
(orders, the stock log, shipment lines, payments, invoices, pickup slots,
products, locations, settings) takes the same lock first. So "is there
still one left?" and "this order takes it" are one step: two shoppers
racing for the last unit both reach this function, one after the other,
and the second one sees the first one's line.

Why here and not in action_checkout's gate. The gate reads and decides
before anything is written; ten checkouts released together all read the
same shelf and all passed, which is how one unit was sold to two orders
and three to ten. A gate cannot close that (AGENTS.md: "Hooks cannot close
a race"); a check the store runs under a lock can. The gate still runs
first, so a shopper hears every problem together and before anything is
written -- this is the part that holds when the gate was raced.

What it refuses: a line of a reserving order for a product sold in the
shop only (products.in_store_only) or beyond the product's online limit
per order (products.online_max_per_order) -- the sentence action_cart and
checkout give too, object_reservations.online_refusal; and a line of an
order that RESERVES (orders.reserves_stock,
stamped by checkout) for a tracked product whose seller does not take
backorders, when on hand less what other live orders hold is less than
this line plus the order's other lines of that product. Everything else is
allowed and untouched: an operator's own order (it does not reserve), a
service or a download (no shelf), a product whose backorder_policy is
`allow` (sold with the shop's open agreement that it is not here yet; the
line still HOLDS, so the next shopper is promised nothing that is owed),
a box without the stock app (no shelf to count).

The arithmetic is object_reservations, shared with the checkout gate and
the storefront so the three cannot disagree. Reads only; never asks who is
writing -- this is a fact about the shelf, not a permission.
"""

import os
from decimal import Decimal

import object_collections
import object_records

INACTIVE = ("false", "0", "no", "off")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _qty(value):
    try:
        return Decimal(_text(value) or "0")
    except Exception:
        return Decimal("0")


def _get(collection, record_id, base):
    """The row, None when absent or not installed. Raises when unreadable."""
    if not record_id:
        return None
    try:
        return object_records.get_collection_record(collection, record_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError,
            object_records.InvalidRecordIdError):
        return None


def _on_hand(product_id, base):
    """The product's level, or None when this box keeps no stock log."""
    import object_stock
    try:
        return object_stock.total_quantity(product_id, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return None


def _unknown(what, exc):
    return {"status": 503,
            "error": (f"The stock held by online orders cannot be counted right now "
                      f"({what}: {str(exc)[:120]}), so this line was not taken. Try "
                      f"again in a moment.")}


def _fmt(value):
    text = format(value.normalize(), "f") if isinstance(value, Decimal) else str(value)
    return text


def LOCKED_CHECK(request):
    """None to allow, or a refusal. See the module docstring."""
    if request.get("action") == "delete":
        return None
    record = request.get("record") or {}
    base = request.get("base_dir") or _base_dir()
    try:
        order = _get("orders", _text(record.get("order_id")), base)
    except Exception as exc:  # noqa: BLE001 -- unknown is not "allowed"
        return _unknown("orders", exc)
    if order is None or _text(order.get("reserves_stock")).lower() not in ("true", "1", "yes", "on"):
        return None
    # Imported here, past the order every operator types (which never
    # reserves): a box whose root modules predate object_reservations still
    # writes those lines rather than failing to load this check for all of
    # them.
    import object_reservations
    if not object_reservations.reserves(order):
        return None
    if _text(order.get("status") or "draft").lower() not in object_reservations.RESERVING_STATUSES:
        return None

    product_id = _text(record.get("product_id"))
    try:
        product = _get("products", product_id, base)
    except Exception as exc:  # noqa: BLE001
        return _unknown("products", exc)
    if product is None:
        return None
    name = _text(product.get("name")) or product_id

    try:
        lines = object_records.read_collection_records("order_lines", base_dir=base)
    except Exception as exc:  # noqa: BLE001
        return _unknown("order_lines", exc)
    line_id = _text(record.get("id"))
    # This order's lines of this product, this one as it is about to be
    # stored: they all have to fit, together -- on the shelf and under the
    # product's per-order online limit.
    wanted = _qty(record.get("quantity")) + sum(
        (_qty(line.get("quantity")) for line in lines
         if _text(line.get("order_id")) == _text(order.get("id"))
         and _text(line.get("product_id")) == product_id
         and _text(line.get("id")) != line_id), Decimal("0"))

    # Sold in the shop only, or over the online limit: no online order
    # holds it, whatever the shelf says (products.in_store_only).
    refusal = object_reservations.online_refusal(product, wanted)
    if refusal:
        return {"status": 409, "error": refusal}

    if not object_reservations.tracked(product):
        return None
    if _text(product.get("backorder_policy")).lower() == "allow":
        return None

    try:
        on_hand = _on_hand(product_id, base)
        if on_hand is None:
            return None
        mine = [_text(line.get("id")) for line in lines
                if _text(line.get("order_id")) == _text(order.get("id"))]
        held = object_reservations.read_holds(
            base, exclude_line_ids=[line_id, *mine]).get(product_id, Decimal("0"))
    except Exception as exc:  # noqa: BLE001
        return _unknown("stock", exc)

    available = on_hand - held
    if wanted <= available:
        return None
    left = available if available > 0 else Decimal("0")
    return {"status": 409,
            "error": (f"Only {_fmt(left)} of {name} can still be reserved online "
                      f"(another order took the rest); this order asked for "
                      f"{_fmt(wanted)}.")}
