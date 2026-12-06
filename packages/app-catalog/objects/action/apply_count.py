"""action_apply_count -- reconcile a physical count against derived stock.

The inventory adjusting entry proper (plan/inventory-adjustments-spec.md
section 4): POST {product_id, location_id, counted_qty, optional counted_on}.
Reads derived on-hand (object_stock -- levels are NEVER stored), computes
the variance, and writes ONE compensating adjustment move: shortage moves
stock OUT of the location, overage moves it IN, zero variance is a no-op.
reason=adjustment + reference "count variance" keeps count corrections
distinguishable from the named loss reasons (waste/theft/... say what
happened; a count variance says only that the book number was wrong).

The variance journal is composed here as well (DR shrinkage / CR inventory
for a shortage, the mirror for an overage): this action writes at the
storage level, which never reaches the event dispatcher, so it cannot rely
on system_stock_books firing. The shared generated_from marker
("stock_moves/{id}") keeps the two paths idempotent against each other.

Who may count: only someone the API would let UPDATE the product and READ
the location (object_access, the same policy file). Until 2026-11-28 any
signed-in user could post a count against anybody's product at anybody's
location, which wrote a stock move into the owner's derived stock and told
the caller the owner's on-hand quantity. Refused and missing are one 404.

Two counts against the same shelf post one variance. A double click (or
two people counting one shelf at once) used to read the same on-hand
figure and BOTH write the adjustment: a shelf counted at 7 of a booked 10
ended at 4, with the shrinkage booked twice. The move id is now derived
from the state the variance was computed from (object_stock.location_state:
which moves the on-hand figure folded), so the second count against the
same state collides on the id inside the write lock and is refused (409)
before anything is written. Once the first move lands the state has
changed, so a later recount is an ordinary count.

Deliberately per-product v1: count-sheet workflows (a counts collection +
a runner) arrive when someone actually counts more than a shelf at a time
(docs/logic-decisions.md #4).

A shortage may say what it was (optional `reason`): `evaporation` (a
liquid that lost volume in storage) or `shrinkage` (missing, cause unknown)
instead of the bare `adjustment`. The move then carries that loss reason
and its journal routes to inventory.journal.<reason>_account, falling back
to the shrinkage account as before. An overage cannot be a loss and is
refused with one.

Expected loss. A product may declare expected_loss_bps -- the shortage a
count normally finds, in basis points of the book quantity (a cask's yearly
evaporation, a bulk bin's handling loss). A shortage above it stands out:
the answer says so (`expected_loss.above_expected`), and where app-assets
is installed a loss event is opened for it (status reported, reported by
the counter, linked to the move, estimated at the journal's amount) so it
is counted on the home page until somebody else looks at it and approves or
rejects it. Within the expectation nothing is opened: a normal loss that
raised a flag every count would train people to ignore the flag. Quantities
here are Decimal throughout (a count of 185.1 litres against a book 190.25
is a 5.15 shortage, and 271 bps of it).
"""

import os
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import object_access
import object_collections
import object_finance
import object_records
import object_stock

ACTOR = "action_apply_count"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and row.get("value"):
                return row["value"].strip()
    except Exception:
        pass
    return default


LOSS_REASONS_AT_COUNT = ("evaporation", "shrinkage")


def _compose_variance_journal(base, move, direction):
    inventory_acct = _setting(base, "inventory.journal.inventory_account")
    shrinkage_acct = _setting(base, "inventory.journal.shrinkage_account")
    reason = move.get("reason") or ""
    if direction == "shortage" and reason in LOSS_REASONS_AT_COUNT:
        shrinkage_acct = _setting(base, f"inventory.journal.{reason}_account", shrinkage_acct)
    if not inventory_acct or not shrinkage_acct:
        return {"ok": True, "skipped": "accounts unconfigured"}
    try:
        quantity = Decimal(str(move.get("quantity") or "0"))
        unit_cost = int(move.get("unit_cost_cents") or 0)
    except (InvalidOperation, ValueError):
        return {"ok": True, "skipped": "no stamped cost; nothing to book"}
    amount = int((quantity * unit_cost).to_integral_value(rounding=ROUND_HALF_UP))
    if amount <= 0:
        return {"ok": True, "skipped": "no stamped cost; nothing to book"}
    if direction == "shortage":
        what = f"Count shortage ({reason})" if reason in LOSS_REASONS_AT_COUNT else "Count shortage"
        debit_acct, credit_acct = shrinkage_acct, inventory_acct
    else:
        debit_acct, credit_acct, what = inventory_acct, shrinkage_acct, "Count overage"
    return object_finance.compose_posted_journal(
        base,
        generated_from=f"stock_moves/{move['id']}",
        date=str(move.get("occurred_at") or "")[:10],
        description=f"{what}: product {move.get('product_id')} x {move.get('quantity')} (count variance)",
        lines=[
            {"account_id": debit_acct, "debit_cents": amount, "credit_cents": 0},
            {"account_id": credit_acct, "debit_cents": 0, "credit_cents": amount},
        ],
        owner_id=move.get("owner_id", ""),
        entity_id=move.get("entity_id", ""),
        actor=ACTOR,
    )


def POST(request):
    identity = request.get("_identity") or {}
    base = _base_dir()
    access = object_access.Access(identity, base_dir=base)
    user_id = access.user_id
    if not user_id:
        return {"status": 403, "error": "Sign in to apply a count."}

    product_id = str(request.get("product_id") or "").strip()
    location_id = str(request.get("location_id") or "").strip()
    if not product_id or not location_id:
        return {"status": 400, "error": "product_id and location_id are required."}
    try:
        counted = Decimal(str(request.get("counted_qty")))
    except (InvalidOperation, TypeError):
        return {"status": 400, "error": "counted_qty must be a number."}
    if counted < 0:
        return {"status": 400, "error": "counted_qty must not be negative."}
    reason = str(request.get("reason") or "adjustment").strip()
    if reason not in ("adjustment",) + LOSS_REASONS_AT_COUNT:
        return {"status": 400, "error": ("reason is adjustment (the default), evaporation "
                                         "or shrinkage.")}

    try:
        product = access.get("products", product_id, action=object_access.UPDATE)
        location = access.get("locations", location_id) if product else None
    except Exception:
        product = location = None
    if not product:
        return {"status": 404, "error": f"Product not found: {product_id}"}
    if not location:
        return {"status": 404, "error": f"Location not found: {location_id}"}

    on_hand, basis = object_stock.location_state(product_id, location_id, base_dir=base)
    variance = counted - on_hand
    if variance == 0:
        return {"status": 200, "variance": "0",
                "note": "count matches the book quantity; no move written"}

    if variance > 0 and reason != "adjustment":
        return {"status": 400, "error": (f"The count found more than the books hold; "
                                         f"{reason} is a loss and cannot add stock.")}

    counted_on = str(request.get("counted_on") or "").strip() or date.today().isoformat()
    move = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"dbbasic:apply_count:{basis}")),
        "product_id": product_id,
        "from_location_id": location_id if variance < 0 else "",
        "to_location_id": location_id if variance > 0 else "",
        "quantity": str(abs(variance)),
        "unit_cost_cents": str(product.get("cost_cents") or "").strip(),
        "reason": reason,
        "reference": "count variance",
        "occurred_at": counted_on,
        "owner_id": user_id,
    }
    if product.get("entity_id"):
        move["entity_id"] = product["entity_id"]
    try:
        # access: system write after the access check above (update on the product, read on the location)
        object_records.create_collection_record("stock_moves", move, base_dir=base,
                                                actor=ACTOR, row_check=access.row_check("create", "stock_moves"))
    except object_records.DuplicateRecordIdError:
        return {"status": 409, "move_id": move["id"],
                "error": ("Another count of this shelf was just applied against "
                          "the same stock (the same variance is already being "
                          "written). Nothing more was written; count again if "
                          "the shelf still disagrees.")}

    direction = "shortage" if variance < 0 else "overage"
    journal = _compose_variance_journal(base, move, direction)
    answer = {"status": 200, "move_id": move["id"], "variance": str(variance),
              "direction": direction, "on_hand_before": str(on_hand),
              "journal": journal}
    expected = _expected_loss(product, on_hand, variance)
    if expected is not None:
        if expected["above_expected"]:
            expected["loss_event"] = _open_loss_event(base, product, move, on_hand, counted,
                                                      expected, user_id, access=access)
        answer["expected_loss"] = expected
    return answer


def _expected_loss(product, on_hand, variance):
    """{expected_bps, actual_bps, above_expected} for a shortage against a
    product that declares an expectation; None when it declares none or the
    count found no shortage. actual_bps is rounded half up; above means
    strictly above, compared exactly (shortage * 10000 > on_hand * expected).
    A shortage from a shelf the books say is empty (or negative) has no rate
    and is always above."""
    text = str(product.get("expected_loss_bps") or "").strip()
    if not text or variance >= 0:
        return None
    try:
        expected_bps = int(text)
    except ValueError:
        return None
    shortage = -variance
    if on_hand <= 0:
        return {"expected_bps": expected_bps, "actual_bps": None, "above_expected": True}
    actual = (shortage * 10000 / on_hand).to_integral_value(rounding=ROUND_HALF_UP)
    return {"expected_bps": expected_bps, "actual_bps": int(actual),
            "above_expected": shortage * 10000 > on_hand * expected_bps}


def _open_loss_event(base, product, move, on_hand, counted, expected, user_id, *, access):
    """A reported loss event for a shortage above normal, or why there is none.

    Soft dependency, the same posture as the journal: loss_events belongs to
    app-assets, which depends on this package and not the other way round,
    so a box without it simply gets the flag in the answer. The id is
    derived from the move, so the event is opened once per move whatever
    retries. A storage-level write: hook_loss_events never runs, so the
    reporter is stamped here, from the signed-in counter -- and the
    loss_events locked check still refuses an approval by that same person.
    """
    try:
        amount = int((Decimal(str(move["quantity"])) * int(move.get("unit_cost_cents") or 0))
                     .to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        amount = 0
    actual = expected.get("actual_bps")
    day = str(move["occurred_at"])[:10]
    event = {
        "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"dbbasic:count_loss:{move['id']}")),
        "occurred_on": day,
        "discovered_on": day,
        "kind": move["reason"] if move["reason"] in LOSS_REASONS_AT_COUNT else "shrinkage",
        "subject": "inventory",
        "what": f"{product.get('name') or product.get('id')}: {move['quantity']} short at count"[:300],
        "how_discovered": (f"Physical count on {day}: the books held {on_hand}, {counted} were "
                           f"counted. The shortage is "
                           f"{actual if actual is not None else 'an undefined share'} bps of the "
                           f"book quantity, above the {expected['expected_bps']} bps this product "
                           f"normally loses."),
        "estimated_amount_cents": str(amount),
        "product_id": product["id"],
        "stock_move_id": move["id"],
        "status": "reported",
        "reported_by": user_id,
        "owner_id": user_id,
    }
    if product.get("entity_id"):
        event["entity_id"] = product["entity_id"]
    try:
        # access: system write of a reported (unapproved) loss for the count the caller just made
        object_records.create_collection_record("loss_events", event, base_dir=base, actor=ACTOR, row_check=access.row_check("create", "loss_events"))
    except object_collections.CollectionNotFoundError:
        return {"skipped": "loss events are not installed (app-assets)"}
    except object_records.DuplicateRecordIdError:
        return {"id": event["id"], "skipped": "already opened for this count"}
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:
        return {"skipped": f"could not open a loss event: {str(exc)[:160]}"}
    return {"id": event["id"], "status": "reported"}
