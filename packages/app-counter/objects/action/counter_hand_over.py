"""action_counter_hand_over -- the customer has their order: the goods leave
the shelf, then the order says collected.

POST {"order_id": "..."}

For a counter or pickup sale (orders.fulfillment_method). Corner Cup sold
all day at the counter and no stock moved, because only a shipment ever
moved stock. This is the hand-over: system_counter_stock's MOVE writes one
sale move per line for whatever has not already left (a shipment's move, an
earlier hand-over, a remake's waste all count), and only then is the order
walked up its ladder to `collected` with collected_at stamped. Moving first
is deliberate: the hold an online order keeps on the shelf is released by
the move, never by the status, so there is no moment where the goods are in
a bag and the shop still shows them available.

Refuses, writing nothing: a sale that is not counter or pickup; a cancelled
one; one with money still owed on an issued bill unless it was booked to pay
at pickup (take the payment first: action_counter_pay); and anything MOVE
refuses (no shop.stock_location, an unreadable cost). Staff only (execute
grant: cashier, shift lead, manager, owner), for an order the caller may
read. A second hand-over of a collected order moves nothing and says so.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import object_access
import object_corrections
import object_execution
import object_record_changes
import object_records
import python_object_runtime

ACTOR = "action_counter_hand_over"
LADDER = ("draft", "confirmed", "preparing", "ready", "collected")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _move(order_id, actor):
    try:
        outcome = object_execution.execute_object(
            python_object_runtime.PythonObjectRuntime(),
            object_execution.ObjectExecutionRequest(
                "system_counter_stock", method="MOVE",
                payload={"order_id": order_id, "actor": actor}))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "status": 503, "error": f"Stock could not be moved: {str(exc)[:160]}"}
    if not outcome.ok:
        message = getattr(outcome.error, "message", "") if outcome.error else ""
        return {"ok": False, "status": 503, "error": message or "system_counter_stock failed"}
    return outcome.result


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to hand over an order."}
    staff = object_corrections.staff_refusal(access, "action_counter_hand_over", doing="hand an order over")
    if staff:
        return staff
    order = access.get("orders", text(request.get("order_id")))
    if order is None:
        return {"status": 404, "error": "No such order."}
    if text(order.get("fulfillment_method")) not in object_corrections.COUNTER_METHODS:
        return {"status": 409, "error": "Only a counter or pickup sale is handed over here; "
                                        "a shipped order leaves with its shipment."}
    status = text(order.get("status") or "draft")
    if status == "collected":
        return {"status": 200, "ok": True, "already": True, "moved": [],
                "note": "This order was already collected."}
    if status not in LADDER:
        return {"status": 409, "error": f"An order that is {status} is not handed over."}
    # access: filtered to the order read through access.get above, and each bill asked about with access.can
    invoices = object_records.read_collection_records("invoices", base_dir=base)
    bills = [b for b in object_corrections.bills_for_order(order, invoices)
             if object_corrections.issued(b) and access.can("read", "invoices", b)]
    owed = sum(object_corrections.cents(b.get("balance_due_cents")) for b in bills)
    if owed > 0 and not object_corrections.truthy(order.get("pay_at_pickup")):
        return {"status": 409, "owed_cents": owed,
                "error": f"{owed} is still owed on this order: take the payment first "
                         f"(action_counter_pay)."}

    actor = f"{ACTOR}:{access.user_id}"
    moved = _move(order["id"], actor)
    if not moved.get("ok"):
        return {"status": moved.get("status") or 409, "error": moved.get("error")}
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    for step in LADDER[LADDER.index(status) + 1:]:
        changes = {"status": step}
        if step == "collected":
            changes["collected_at"] = now
        # access: system write after access check above (access.get on the order)
        object_records.update_collection_record("orders", order["id"], changes,
                                                base_dir=base, actor=actor, row_check=access.row_check("update", "orders"))
    return {"status": 200, "ok": True, "order_id": order["id"], "moved": moved.get("moved", []),
            "owed_cents": owed}


def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason("handed over at the counter"):
        return _post(request)
