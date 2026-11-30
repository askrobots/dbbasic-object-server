"""system_counter_stock -- goods handed over the counter leave the shelf.

**What was wrong (Corner Cup, a Haiku simulation of a counter cafe).**
Stock moved only through a shipment: system_shop_fulfillment raises one on
payment when shop.auto_fulfill is on, and system_order_fulfillment writes
the sale moves when it ships, from shop.stock_location. A counter or pickup
sale with auto_fulfill off, or no stock location, or no shipment, never
moved anything: the cafe sold soup all day and the shelf said it still had
all of it.

**When goods leave.** At the hand-over: action_counter_hand_over (served
at the counter, collected at pickup) calls MOVE here before it marks the
order collected, and this object also HANDLES orders updated to
`collected` for a counter or pickup order, so a status set any other way
(over the API, with reactions on) moves the goods too. One `sale` move per
order line, from shop.stock_location to shop.customer_location, carrying
object_corrections.counter_marker(order, line) in its reference.

**Nothing counted twice.** What still has to move for a line is its
quantity less what object_reservations.moved_by_line says already moved for
it: a shipment's sale move (shop_fulfillment's auto path), an earlier
hand-over, a remake's waste. The same fold is what holds stock for an
online order, so the instant this move exists the hold is the move; the
order is marked collected only after (a hold released on the status before
the move landed would show goods available that are already in a bag).
system_order_fulfillment subtracts these moves in turn, so a shipment
recorded after a hand-over moves nothing again. A replay finds its marker.

**Costed like a shipped sale**: the moving weighted average on the shelf
(object_stock.average_cost_for_product), else the product's cost_cents.
Unlike the shipment handler (a reaction that cannot refuse a parcel that
left) MOVE is asked by a person at the counter, so an unreadable cost or a
missing shop.stock_location REFUSES and names what to configure, writing
nothing. The reaction path reports the same in its result and moves
nothing; the next hand-over or replay moves it.
"""

from __future__ import annotations

import os
from datetime import date

import object_collections
import object_corrections
import object_ids
import object_records
import object_reservations
import object_stock

HANDLES = ["orders.record.updated"]
ACTOR = "system_counter_stock"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _rows(base, collection):
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []


def _setting(base, key):
    for row in _rows(base, "app_settings"):
        if object_corrections.text(row.get("key")) == key and object_corrections.text(row.get("value")):
            return object_corrections.text(row["value"])
    return ""


def plan(base, order):
    """(moves to write, refusal or ""). Reads only."""
    text = object_corrections.text
    lines = [row for row in _rows(base, "order_lines") if text(row.get("order_id")) == text(order.get("id"))]
    products = {text(p.get("id")): p for p in _rows(base, "products")}
    tracked = {pid: object_reservations.tracked(p) for pid, p in products.items()}
    moved = object_reservations.moved_by_line(_rows(base, "stock_moves"), _rows(base, "shipment_lines"))
    pending = object_corrections.to_move(lines, moved, tracked)
    if not pending:
        return [], ""
    if _text_dropship(order):
        return [], ""
    from_location = _setting(base, "shop.stock_location")
    if not from_location:
        return [], ("shop.stock_location is not configured, so the shop does not know which "
                    "shelf the goods leave from. Set it in app_settings; nothing was moved.")
    to_location = _setting(base, "shop.customer_location")
    moves = []
    for line, quantity in pending:
        product_id = text(line.get("product_id"))
        try:
            cost = object_stock.average_cost_for_product(product_id, base_dir=base)
        except Exception as exc:  # noqa: BLE001
            return [], (f"The cost of {text(line.get('description'))} could not be read "
                        f"({str(exc)[:120]}); nothing was moved. Try again in a moment.")
        cost = cost or object_corrections.cents(products[product_id].get("cost_cents")) or None
        move = {"id": object_ids.new_uuid4(), "product_id": product_id,
                "from_location_id": from_location, "quantity": object_corrections.fmt_qty(quantity),
                "reason": "sale",
                "reference": (f"{object_corrections.counter_marker(order['id'], line['id'])} "
                              f"{text(order.get('number'))}").strip(),
                "occurred_at": date.today().isoformat(),
                "owner_id": text(order.get("owner_id"))}
        if to_location:
            move["to_location_id"] = to_location
        if cost:
            move["unit_cost_cents"] = str(cost)
        moves.append(move)
    return moves, ""


def _text_dropship(order):
    return object_corrections.text(order.get("fulfillment_source")) == "dropship"


def write(base, moves, actor):
    for move in moves:
        object_records.create_collection_record("stock_moves", move, base_dir=base, actor=actor)
    return [m["id"] for m in moves]


def MOVE(request):
    """Called in process by action_counter_hand_over before it marks the
    order collected. {"order_id", "actor"} -> {"ok", "moved": [...]} or
    {"ok": False, "status", "error"}."""
    base = request.get("base_dir") or _base_dir()
    try:
        order = object_records.get_collection_record("orders", object_corrections.text(request.get("order_id")),
                                                     base_dir=base)
    except Exception:
        return {"ok": False, "status": 404, "error": "No such order."}
    try:
        moves, refusal = plan(base, order)
    except Exception as exc:  # noqa: BLE001 -- an unreadable ledger is not "nothing to move"
        return {"ok": False, "status": 503,
                "error": f"The stock log could not be read ({str(exc)[:120]}); nothing was moved."}
    if refusal:
        return {"ok": False, "status": 409, "error": refusal}
    return {"ok": True, "moved": write(base, moves, object_corrections.text(request.get("actor")) or ACTOR)}


def EVENT(request):
    """Reaction: an order of a counter or pickup sale reached `collected`."""
    base = _base_dir()
    record_id = object_corrections.text(request.get("record_id") or request.get("id"))
    if object_corrections.text(request.get("collection")) != "orders" or not record_id:
        return {"ok": True, "skipped": "not an orders event"}
    try:
        order = object_records.get_collection_record("orders", record_id, base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "order gone"}
    if (object_corrections.text(order.get("status")) != "collected"
            or object_corrections.text(order.get("fulfillment_method")) not in object_corrections.COUNTER_METHODS
            or object_corrections.text(order.get("doc_type") or "sale") != "sale"):
        return {"ok": True, "skipped": "not a collected counter or pickup sale"}
    try:
        moves, refusal = plan(base, order)
        if refusal:
            return {"ok": False, "warning": refusal}
        return {"ok": True, "moved": write(base, moves, ACTOR)}
    except Exception as exc:  # noqa: BLE001 -- a reaction never raises into the dispatcher
        return {"ok": False, "error": str(exc)[:200]}


POST = EVENT
