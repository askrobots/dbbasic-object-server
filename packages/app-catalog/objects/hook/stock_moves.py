"""Pre-write hook for stock_moves: loss-shape gates + cost stamping.

Three jobs (the first two from plan/inventory-adjustments-spec.md):

- GATES the schema can't express: quantity must be positive (direction
  comes from from/to locations, corrections are new compensating moves --
  never negative quantities; the numeric-range repeat counter ticks again,
  see docs/logic-decisions.md #4), and a LOSS move (waste/breakage/theft/
  expiry/damage/disaster) must leave a real location and have no
  destination -- you cannot waste goods INTO a shelf.

- STAMPS unit_cost_cents when the client omitted it (docs/logic-decisions.md
  #1: the cost at the moment of movement; editing the product's cost
  tomorrow must not reprice yesterday's loss). A client-supplied cost is
  kept -- purchases carry their invoice cost. A SALE is stamped with the
  moving weighted average of stock actually on hand; everything else, and
  a sale with no priced acquisitions behind it, falls back to
  products.cost_cents.

- THE LEDGER IS APPEND-ONLY. Stock levels ARE the moves (AGENTS.md): there
  is no other number, so editing or deleting a move rewrites what is on the
  shelf with nothing to show for it. This docstring used to say "updates
  never carry business meaning here" and the hook returned None for them,
  while the permission rule let the owner PUT and DELETE: a purchase of 10
  was edited to -1000, a waste move was given a destination and became a
  receipt, and a deleted purchase took on-hand from 10 to 0. Now somebody
  who is not an admin can change nothing about a move and cannot delete
  one -- the correction is a new compensating move, which is what the
  quantity gate's own refusal has always said. An admin can do both (a
  mistyped ledger has to be repairable by somebody), but an admin's edit
  still passes the shape gates above. The cost stamp is create-only: an
  edit never re-prices a move.

Trusted server-side writers (receipt posting, order fulfilment, counts,
returns, drop-ship) go through object_records and do not reach this hook.

A read this hook needs and cannot make is a refusal (503), never a
fallback: stamping a sale at the typed-in standard cost because the
average could not be read is a wrong number written down for good.
"""

import os
from decimal import Decimal, InvalidOperation

import object_collections
import object_records
import object_stock

LOSS_REASONS = {"waste", "breakage", "theft", "expiry", "damage", "disaster"}

_MISSING = (object_records.RecordNotFoundError,
            object_collections.CollectionNotFoundError,
            object_records.InvalidRecordIdError)


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _stored(value):
    return "" if value is None else str(value)


def _is_admin(request):
    roles = (request.get("subject") or {}).get("roles") or []
    return "admin" in roles


def BEFORE_WRITE(request):
    action = request.get("action")
    if action == "delete":
        if not _is_admin(request):
            return {"error": "A stock move is not deleted: stock levels are the "
                             "moves. Correct it with a new compensating move.",
                    "status": 409}
        return None
    if action not in ("create", "update"):
        return None
    record = request.get("record") or {}

    if action == "update":
        existing = request.get("existing") or {}
        changes = request.get("changes") or {}
        # A change is a submitted field whose value would differ: a form
        # posts everything it shows.
        changed = sorted(name for name in changes
                         if name != "id" and _stored(record.get(name)) != _stored(existing.get(name)))
        if not changed:
            return None
        if not _is_admin(request):
            return {"error": f"A stock move is not edited ({', '.join(changed)}): "
                             "stock levels are the moves. Correct it with a new "
                             "compensating move.",
                    "status": 409}

    try:
        quantity = Decimal(str(record.get("quantity") or "0"))
    except InvalidOperation:
        return None  # schema validation reports the type error properly
    if quantity <= 0:
        return {"error": "Stock move quantity must be positive -- direction "
                         "comes from the from/to locations, and corrections "
                         "are new compensating moves, never negative rows.",
                "status": 400}

    reason = (record.get("reason") or "").strip()
    if reason in LOSS_REASONS:
        if not (record.get("from_location_id") or "").strip():
            return {"error": f"A {reason} move must say which location the "
                             "goods left (from_location_id is required for "
                             "loss reasons).",
                    "status": 400}
        if (record.get("to_location_id") or "").strip():
            return {"error": f"A {reason} move cannot have a destination -- "
                             "lost goods leave the system. Clear "
                             "to_location_id, or use reason=transfer.",
                    "status": 400}

    if action != "create":
        return None  # the cost is stamped at the moment of movement, once

    if not str(record.get("unit_cost_cents") or "").strip():
        product_id = record.get("product_id") or ""

        # A SALE is valued, not priced. The cost that leaves with the goods
        # is the moving weighted average of what is actually on the shelf
        # (object_stock.weighted_average_cost_cents) -- computed here,
        # BEFORE this move joins the log, so it is the average at the
        # moment of sale and excludes the sale itself.
        #
        # products.cost_cents is a standard cost: a planning figure someone
        # typed, not what was paid. It stays the fallback for a product
        # with no priced acquisitions yet, and it stays the primary for
        # losses -- writing off a broken mug at standard cost is fine,
        # while reporting cost of SALES at a typed-in number is how gross
        # margin quietly becomes fiction.
        if reason == "sale":
            try:
                average = object_stock.average_cost_for_product(
                    product_id, base_dir=_base_dir())
            except Exception:
                # Falling through to products.cost_cents here stamped a
                # sale of stock bought at 800 with the typed-in 500, for
                # good: the stamp is a point-in-time fact.
                return {"error": "The stock ledger could not be read, so this "
                                 "sale cannot be costed at what the goods on "
                                 "hand actually cost. Nothing was recorded.",
                        "status": 503}
            if average:
                stamped = dict(record)
                stamped["unit_cost_cents"] = str(average)
                return {"record": stamped}

        try:
            product = object_records.get_collection_record(
                "products", product_id, base_dir=_base_dir())
        except _MISSING:
            return None  # relation validation owns a missing product
        except Exception:
            return {"error": "The product could not be read, so this move "
                             "cannot be stamped with its cost. Nothing was "
                             "recorded.",
                    "status": 503}
        cost = str(product.get("cost_cents") or "").strip()
        if cost:
            stamped = dict(record)
            stamped["unit_cost_cents"] = cost
            return {"record": stamped}
    return None
