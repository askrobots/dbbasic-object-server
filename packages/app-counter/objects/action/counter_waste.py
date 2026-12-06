"""action_counter_waste -- record what was thrown away, by count or by weight.

POST {"mode": "count", "product_id": "croissant", "quantity": "3",
      "reason_code": "quality", "destination": "compost", ...}
POST {"mode": "weight", "category": "peelings", "weight_grams": "4200",
      "reason_code": "quality", "destination": "animal_feed",
      "recipient_contact_id": "...", "needs_licence": "true",
      "licence_number": "...", "licence_expires_on": "2027-03-31"}

See waste_logs.json for the shape and why it has two modes. By count, a
`waste` stock move leaves shop.stock_location (required: without it nothing
is written and the answer names it), costed at the moving weighted average,
and the row's estimated cost is quantity x that cost. By weight, no stock
moves; the estimate is grams x the cost per kilo in force now
(counter.waste_cost_per_kg_cents.<category>, else
counter.waste_cost_per_kg_cents), stamped on the row, or blank with a warning
when none is set -- an unknown cost is not a zero one.

Licences: recorded and warned about (object_corrections.licence_warning),
never decided. The books: this writes at storage level, so the waste move's
journal comes from system_stock_books through the change-log replay
(docs/logic-decisions.md #9; reactions are off on a stock install). What
this action can do at the counter is SAY when that journal will not happen
-- books installed but the inventory accounts unset or missing from the
chart -- and it does, in `books_warning`, instead of letting the move sit
unbooked in silence (Corner Cup's empty journals).

Staff (cashier and up, checked here whatever the server's enforcement
setting: object_corrections.staff_refusal); the row's owner is the person
who recorded it. By count, the product is read under the action's own
authority, as the other counter actions reach records the cashier holds
no update on (the action is the grant); a deny rule naming the caller for
it still wins and is answered as a missing product, and a caller who is
not staff is refused before any lookup, so the answer confirms no ids. A
cashier writes off up to counter.waste_approval_quantity of it
in one entry (unset: DEFAULT_LIMIT; not a number: 0). Above that the entry
cites a counter_approvals row of kind waste naming the product and at
least the quantity, given by somebody else and spent once; whoever may
give approvals approves their own, as with corrections. By weight nothing
leaves the shelf and no limit applies.
"""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

import object_access
import object_collections
import object_corrections
import object_finance
import object_ids
import object_record_changes
import object_records
import object_reservations
import object_stock

ACTOR = "action_counter_waste"
PER_KG = "counter.waste_cost_per_kg_cents"
LIMIT_KEY = "counter.waste_approval_quantity"
# Unset: a cashier writes off up to this many of one product in one entry
# without an approval. The refund threshold's unset value is 0 (approval
# always), but here that would stop the ordinary waste a counter records
# every day (Corner Cup's cashier binning three soups from a burnt pot), so
# the default is the smallest that keeps that working. A value that is not
# a number is 0: approval always, never no limit.
DEFAULT_LIMIT = Decimal("3")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _settings(base):
    try:
        # access: box configuration
        rows = object_records.read_collection_records("app_settings", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return {}
    return {object_corrections.text(r.get("key")): object_corrections.text(r.get("value")) for r in rows}


def _limit(settings):
    raw = settings.get(LIMIT_KEY, "")
    if not raw:
        return DEFAULT_LIMIT
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return Decimal("0")
    return value if value.is_finite() and value > 0 else Decimal("0")


def _books_warning(base, settings, reason, *, access):
    try:
        # access: only whether the books exist is read, nothing of them is returned
        access.fenced("fin_journals", object_records.read_collection_records("fin_journals", base_dir=base))
    except object_collections.CollectionNotFoundError:
        return ""
    except object_access.MUST_ESCAPE:
        raise
    except Exception:
        return "The books could not be read, so whether this waste will be booked is unknown."
    inventory = settings.get("inventory.journal.inventory_account", "")
    loss = (settings.get(f"inventory.journal.{reason}_account", "")
            or settings.get("inventory.journal.shrinkage_account", ""))
    needed = [k for k, v in (("inventory.journal.inventory_account", inventory),
                             ("inventory.journal.shrinkage_account", loss)) if not v]
    if needed:
        return (f"The books will not receive this waste: set {' and '.join(needed)} in "
                f"app_settings to accounts in the chart of accounts.")
    missing = object_finance.accounts_missing(base, [inventory, loss])
    if missing is object_finance.UNREADABLE:
        return "The chart of accounts could not be read, so whether this waste will be booked is unknown."
    if missing:
        return (f"The books will not receive this waste: the chart of accounts has no account "
                f"{', '.join(repr(m) for m in missing)}.")
    return ""


def _post(request):
    text = object_corrections.text
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if not access.signed_in:
        return {"status": 401, "error": "Sign in to record waste."}
    staff = object_corrections.staff_refusal(access, "action_counter_waste", doing="record waste")
    if staff:
        return staff
    mode = text(request.get("mode") or "count")
    if mode not in ("count", "weight"):
        return {"status": 400, "error": "mode is count or weight."}
    destination = text(request.get("destination") or "trash")
    if destination not in object_corrections.WASTE_DESTINATIONS:
        return {"status": 400, "error": ("destination is one of "
                                         + ", ".join(object_corrections.WASTE_DESTINATIONS) + ".")}
    # access: reason codes are shop configuration every staff role reads
    reasons = access.fenced("correction_reasons", object_records.read_collection_records("correction_reasons", base_dir=base))
    reason, why = object_corrections.find_reason(reasons, request.get("reason_code"), "waste")
    if reason is None:
        return {"status": 422, "error": why}
    recipient = text(request.get("recipient_contact_id"))
    if recipient and access.get("contacts", recipient) is None:
        return {"status": 404, "error": "No such contact to record as the recipient."}

    settings = _settings(base)
    today = date.today().isoformat()
    log_id = object_ids.new_uuid4()
    row = {"id": log_id, "mode": mode, "reason_code": text(reason.get("code")),
           "destination": destination, "recipient_contact_id": recipient,
           "needs_licence": "true" if object_corrections.truthy(request.get("needs_licence")) else "false",
           "licence_number": text(request.get("licence_number"))[:120],
           "licence_expires_on": text(request.get("licence_expires_on"))[:10],
           "note": text(request.get("note"))[:300],
           "occurred_at": (text(request.get("occurred_at"))
                           or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")),
           "owner_id": access.user_id}
    row["licence_warning"] = object_corrections.licence_warning(
        needs_licence=row["needs_licence"], licence_number=row["licence_number"],
        expires_on=row["licence_expires_on"], today=today)
    warnings = [row["licence_warning"]] if row["licence_warning"] else []
    move = None
    approval = None
    if mode == "count":
        product_id = text(request.get("product_id"))
        quantity = object_corrections.qty(request.get("quantity") or "1")
        if not product_id or not quantity.is_finite() or quantity <= 0:
            return {"status": 400, "error": "By count: product_id and a quantity above zero."}
        # Read under the action's own authority: the action is the grant
        # (staff_refusal above ran first, so a caller who is not staff never
        # reaches this lookup and its answer confirms no ids). A deny rule
        # that names the caller for this product still wins, and is answered
        # as a missing product.
        try:
            # access: staff action after staff_refusal above; only whether the item is stocked and its cost are used, nothing of it is returned, and a deny rule is honoured below
            product = object_records.get_collection_record("products", product_id, base_dir=base)
        except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError,
                object_collections.CollectionNotFoundError):
            product = None
        if product is None or object_corrections.denied_by_rule(access, "read", "products", product):
            return {"status": 404, "error": "No such product to record waste of."}
        limit = _limit(settings)
        if quantity > limit and not access.can("create", "counter_approvals", None):
            approval_id = text(request.get("approval_id"))
            if not approval_id:
                return {"status": 403, "approval_required": True,
                        "error": (f"Writing off more than {object_corrections.fmt_qty(limit)} in "
                                  f"one entry needs a manager's approval ({LIMIT_KEY}). Ask a "
                                  f"manager to approve it and pass approval_id.")}
            approval = access.get("counter_approvals", approval_id)
            refusal = object_corrections.waste_approval_refusal(
                approval, product_id=product_id, quantity=quantity, caller=access.user_id)
            if refusal:
                return {"status": 403, "approval_required": True, "error": refusal}
        row.update({"product_id": product_id, "quantity": object_corrections.fmt_qty(quantity)})
        if object_reservations.tracked(product):
            shelf = settings.get("shop.stock_location", "")
            if not shelf:
                return {"status": 409, "error": ("shop.stock_location is not configured, so the "
                                                 "waste cannot say which shelf it left. Set it in "
                                                 "app_settings; nothing was recorded.")}
            try:
                cost = object_stock.average_cost_for_product(product_id, base_dir=base)
            except Exception as exc:  # noqa: BLE001
                return {"status": 503, "error": f"The cost could not be read ({str(exc)[:120]}); "
                                                f"nothing was recorded."}
            cost = cost or object_corrections.cents(product.get("cost_cents")) or None
            move = {"id": object_ids.new_uuid4(), "product_id": product_id,
                    "from_location_id": shelf, "quantity": row["quantity"], "reason": "waste",
                    "reference": f"waste_logs/{log_id}", "occurred_at": today,
                    "owner_id": text(product.get("owner_id")) or access.user_id}
            if cost:
                move["unit_cost_cents"] = str(cost)
            row["stock_move_id"] = move["id"]
            estimate = object_corrections.count_cost(quantity, cost or "")
        else:
            estimate = object_corrections.count_cost(quantity, product.get("cost_cents"))
        if estimate is None:
            warnings.append("This item has no cost recorded, so the waste has no estimated cost.")
    else:
        category = text(request.get("category"))
        grams = text(request.get("weight_grams"))
        if not category or not grams.isdigit():
            return {"status": 400, "error": "By weight: a category (bin) and weight_grams, a whole number."}
        per_kg = settings.get(f"{PER_KG}.{category}", "") or settings.get(PER_KG, "")
        row.update({"category": category[:80], "weight_grams": grams})
        if per_kg:
            row["cost_per_kg_cents"] = per_kg
        estimate = object_corrections.weight_cost(grams, per_kg)
        if estimate is None:
            warnings.append(f"No cost per kilo is set ({PER_KG}), so this waste has no estimated "
                            f"cost; it is recorded by weight only.")
    if estimate is not None:
        row["estimated_cost_cents"] = str(estimate)
    books_warning = _books_warning(base, settings, "waste", access=access) if move else ""
    actor = f"{ACTOR}:{access.user_id}"
    spent = None
    if approval is not None:
        row["approval_id"] = text(approval.get("id"))
        now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        spent = {"used_at": now, "used_for": f"waste_logs/{log_id}"}
    # Every row this writes is asked of the caller's require rules before the
    # first is written, so a refusal never leaves the approval spent.
    if not ((move is None or access.within_requires("create", "stock_moves", move))
            and access.within_requires("create", "waste_logs", row)
            and (spent is None or access.within_requires("update", "counter_approvals",
                                                         {**approval, **spent}))):
        raise object_records.RowRefusedError(
            "A required condition refuses a row this waste record would write. Nothing was recorded.")
    if approval is not None:
        try:
            # access: system write after access check above (access.get on the approval)
            object_records.update_collection_record(
                "counter_approvals", approval["id"], spent,
                base_dir=base, actor=actor, preserve_read_only=True,
                expected_rev=object_records.compute_record_rev(approval), row_check=access.row_check("update", "counter_approvals"))
        except object_access.MUST_ESCAPE:
            raise
        except Exception as exc:  # noqa: BLE001
            return {"status": 409, "error": f"That approval could not be spent ({str(exc)[:160]}); "
                                            f"it may have just been used. Nothing was recorded."}
    moved = False
    try:
        if move:
            # access: system write after access check above (staff action; the waste of a stocked item)
            object_records.create_collection_record("stock_moves", move, base_dir=base, actor=actor, row_check=access.row_check("create", "stock_moves"))
            moved = True
        # access: system write after access check above (the caller's own waste record)
        object_records.create_collection_record("waste_logs", row, base_dir=base, actor=actor,
                                                preserve_read_only=True, row_check=access.row_check("create", "waste_logs"))
    except Exception as exc:  # noqa: BLE001
        if approval is not None and not moved:
            try:
                # access: claim clear (same row and field this request claimed)
                object_records.update_collection_record(
                    "counter_approvals", approval["id"], {"used_at": "", "used_for": ""},
                    base_dir=base, actor=actor, preserve_read_only=True)
            except Exception:  # noqa: BLE001
                pass
        if isinstance(exc, object_access.MUST_ESCAPE):
            raise
        return {"status": getattr(exc, "status", None) or 409,
                "error": (f"Nothing more was recorded: {str(exc)[:200]}"
                          + (f" (the stock move {move['id']} was written)" if moved else ""))}
    out = {"status": 200, "ok": True, "waste_log_id": log_id,
           "estimated_cost_cents": estimate, "stock_move_id": move["id"] if move else "",
           "warnings": warnings}
    if books_warning:
        out["books_warning"] = books_warning
    return out


def _t(value):
    return str(value if value is not None else "").strip()


def POST(request):
    """Every record change this action writes carries why, as the history
    entry's message (object_record_changes.change_reason)."""
    with object_record_changes.change_reason(f"waste ({_t(request.get('reason_code'))}, {_t(request.get('mode')) or 'count'})" + (f": {_t(request.get('note'))}" if _t(request.get("note")) else "")):
        return _post(request)
