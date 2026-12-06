"""action_counter_remake -- make an item again: a waste move for the unit
that went in the bin, a zero-priced kitchen ticket line for the new one,
and a remakes record linking both to the original line.

POST {"order_line_id": "...", "quantity": "1", "reason_code": "quality",
      "note": "...", "approval_id": "..."}

Corner Cup remade dishes by editing the paid line. That turned three facts
(the sale, the kitchen's second go, the waste) into one edit that said
none of them. Here the sale stays exactly as charged; the replacement is a
new order line at price zero with remake_of_line_id (the paid bill's lines
stay frozen, and a zero-priced line is the one line the freeze lets onto a
paid order); the wasted unit is a `waste` stock move.

**Which line the waste counts for**, so the shelf goes down by exactly the
two items used: if the original line still has units that have not left
the shelf, the waste is one of those (marker orders/{order}:line/{original})
and the remake line is what the hand-over will move; if the original was
already handed over, the waste is the remake's own unit (marker on the
remake line), because the original already left as a sale and the second
dish is the one that cost the shop without revenue. object_reservations
reads both markers, so neither the hand-over nor a hold counts it again.

Staff (cashier and up). A reason marked needs_manager needs an approval
(counter_approvals, kind remake) unless the caller may give one.
A tracked product needs shop.stock_location; without it nothing is
written and the answer names the setting. Writes: the ticket line, then the
waste move, then the record; a failure part way says what landed.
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
import object_reservations
import object_stock

ACTOR = "action_counter_remake"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _rows(base, collection, *, access):
    try:
        # access: rows read here are filtered to the order and product the caller read through access.get above
        return access.fenced(collection, object_records.read_collection_records(collection, base_dir=base))
    except object_collections.CollectionNotFoundError:
        return []


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to record a remake."}
    staff = object_corrections.staff_refusal(access, "action_counter_remake", doing="record a remake")
    if staff:
        return staff
    line = access.get("order_lines", text(request.get("order_line_id")))
    if line is None:
        return {"status": 404, "error": "No such order line."}
    order = access.get("orders", text(line.get("order_id")))
    if order is None:
        return {"status": 404, "error": "No order for that line."}
    if text(line.get("voided_at")):
        return {"status": 409, "error": "That item was voided; there is nothing to remake."}
    quantity = object_corrections.qty(request.get("quantity") or "1")
    if quantity <= 0 or quantity > object_corrections.qty(line.get("quantity")):
        return {"status": 409, "error": (f"A remake is of 1 to {text(line.get('quantity'))} of "
                                         f"this item.")}
    # access: reason codes are shop configuration every staff role reads
    reasons = access.fenced("correction_reasons", object_records.read_collection_records("correction_reasons", base_dir=base))
    reason, why = object_corrections.find_reason(reasons, request.get("reason_code"), "remake")
    if reason is None:
        return {"status": 422, "error": why}
    who = access.user_id
    approval = None
    if object_corrections.truthy(reason.get("needs_manager")) and not access.can(
            "create", "counter_approvals", None):
        approval = access.get("counter_approvals", text(request.get("approval_id")))
        refusal = object_corrections.approval_refusal(
            approval, kind="remake", order_line_id=text(line.get("id")), amount=0, caller=who)
        if refusal:
            return {"status": 403, "approval_required": True,
                    "error": f"This reason needs a manager's approval: {refusal}"}

    product_id = text(line.get("product_id"))
    product = None
    if product_id:
        try:
            # access: the product of an order line the caller read through access.get above; only whether it is stocked and its cost are used, and nothing of it is returned
            product = access.fenced_row("products", object_records.get_collection_record("products", product_id, base_dir=base))
        except (object_records.RecordNotFoundError, object_collections.CollectionNotFoundError,
                object_records.InvalidRecordIdError):
            product = None
    tracked = object_reservations.tracked(product)
    from_location = ""
    cost = None
    moved = {}
    if tracked:
        from_location = next((text(r.get("value")) for r in _rows(base, "app_settings", access=access)
                              if text(r.get("key")) == "shop.stock_location"), "")
        if not from_location:
            return {"status": 409, "error": ("shop.stock_location is not configured, so the waste "
                                             "cannot say which shelf it came from. Set it in "
                                             "app_settings; nothing was recorded.")}
        try:
            cost = object_stock.average_cost_for_product(product_id, base_dir=base)
            moved = object_reservations.moved_by_line(_rows(base, "stock_moves", access=access),
                                                      _rows(base, "shipment_lines", access=access))
        except Exception as exc:  # noqa: BLE001
            return {"status": 503, "error": f"The stock log could not be read ({str(exc)[:120]}); "
                                            f"nothing was recorded."}
        cost = cost or object_corrections.cents(product.get("cost_cents")) or None

    remake_id = object_ids.new_uuid4()
    new_line_id = object_ids.new_uuid4()
    actor = f"{ACTOR}:{who}"
    qty_text = object_corrections.fmt_qty(quantity)
    unmoved = object_corrections.qty(line.get("quantity")) - moved.get(text(line.get("id")), 0)
    waste_for = text(line.get("id")) if unmoved >= quantity else new_line_id
    done = []
    try:
        ticket = {"id": new_line_id, "order_id": text(order.get("id")), "product_id": product_id,
                  "description": f"{text(line.get('description'))} (remake)",
                  "quantity": qty_text, "unit_price_cents": "0", "modifier_cents": "0",
                  "line_total_cents": "0", "line_tax_cents": "0",
                  "line_note": text(line.get("line_note")),
                  "remake_of_line_id": text(line.get("id")),
                  "owner_id": text(order.get("owner_id"))}
        if text(line.get("unit_code")):
            # The remake counts in the unit the original did (app-exchange's
            # units on lines): a second kilogram, not a second "one".
            ticket["unit_code"] = text(line.get("unit_code"))
        # access: system write after access check above (access.get on the order and its line)
        object_records.create_collection_record("order_lines", ticket, base_dir=base, actor=actor,
                                                preserve_read_only=True, row_check=access.row_check("create", "order_lines"))
        done.append(f"order_lines/{new_line_id}")
        waste_id = ""
        if tracked:
            move = {"id": object_ids.new_uuid4(), "product_id": product_id,
                    "from_location_id": from_location, "quantity": qty_text, "reason": "waste",
                    "reference": (f"{object_corrections.counter_marker(order['id'], waste_for)} "
                                  f"remakes/{remake_id}"),
                    "occurred_at": date.today().isoformat(),
                    "owner_id": text(order.get("owner_id"))}
            if cost:
                move["unit_cost_cents"] = str(cost)
            # access: system write after access check above (access.get on the product)
            object_records.create_collection_record("stock_moves", move, base_dir=base, actor=actor, row_check=access.row_check("create", "stock_moves"))
            waste_id = move["id"]
            done.append(f"stock_moves/{waste_id}")
        record = {"id": remake_id, "order_id": text(order.get("id")),
                  "original_line_id": text(line.get("id")), "remake_line_id": new_line_id,
                  "waste_move_id": waste_id, "quantity": qty_text,
                  "reason_code": text(reason.get("code")),
                  "note": text(request.get("note"))[:300], "owner_id": who}
        if approval is not None:
            record["approval_id"] = text(approval.get("id"))
            now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            # access: system write after access check above (access.get on the approval)
            object_records.update_collection_record(
                "counter_approvals", approval["id"], {"used_at": now, "used_for": f"remakes/{remake_id}"},
                base_dir=base, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(approval), row_check=access.row_check("update", "counter_approvals"))
        # access: system write after access check above (the remake of a line the caller read)
        object_records.create_collection_record("remakes", record, base_dir=base, actor=actor, row_check=access.row_check("create", "remakes"))
    except Exception as exc:  # noqa: BLE001
        return {"status": getattr(exc, "status", None) or 409,
                "error": (f"The remake stopped part way: {str(exc)[:200]}. "
                          + (f"Already written: {', '.join(done)}." if done else "Nothing was written.")),
                "changed": done}
    return {"status": 200, "ok": True, "remake_id": remake_id, "remake_line_id": new_line_id,
            "waste_move_id": waste_id, "waste_counts_for_line": waste_for if tracked else ""}


def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"remake ({_t(request.get('reason_code'))})" + (f": {_t(request.get('note'))}" if _t(request.get("note")) else "")):
        return _post(request)
