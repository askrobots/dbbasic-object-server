"""system_stock_books -- inventory losses reach the books.

Event handler (HANDLES stock_moves.record.created): when a LOSS move lands
(waste/breakage/theft/expiry/damage/disaster -- plan/inventory-adjustments-
spec.md), compose and post DR loss-expense / CR inventory-asset for
round(quantity * unit_cost_cents), through the shared composer
(object_finance.compose_posted_journal -- this module is the third
composer, the one that triggered the doctrine-#4 extraction).

Count variances (reason=adjustment, written by action_apply_count) compose
too: a shortage books like a loss; an overage books the mirror (DR
inventory / CR shrinkage). Transfer-shaped adjustments (both locations set)
carry no financial meaning and are skipped.

Account mapping is configuration (app_settings):
  inventory.journal.inventory_account   the CR side (asset)
  inventory.journal.shrinkage_account   the default DR side (expense)
  inventory.journal.{reason}_account    optional per-reason DR override --
                                        e.g. route theft to its own account
                                        for the insurance claim.
Soft dependency, same posture as system_books: books absent or accounts
unmapped -> skip with a reason; stock keeping works without books.

COGS-on-sale composes too, now that a valuation method exists: a sale
move books DR cost-of-goods-sold / CR inventory from the cost STAMPED on
the move (hook_stock_moves stamps the moving weighted average at write
time -- object_stock.weighted_average_cost_cents). This handler never
values anything itself; a costless sale skips rather than reaching for
the product's current cost, because picking a valuation method by
accident inside a handler is exactly what the old boundary existed to
prevent. Purchase composition (DR inventory / CR payable) is still not
here -- that belongs with receiving, which has its own composer.
"""

import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import object_finance
import object_collections
import object_records

HANDLES = ["stock_moves.record.created"]

ACTOR = "system_stock_books"

LOSS_REASONS = {"waste", "breakage", "theft", "expiry", "damage", "disaster",
                "evaporation", "shrinkage"}


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _setting(base, key, default=""):
    try:
        for row in object_records.read_collection_records("app_settings", base_dir=base):
            if row.get("key") == key and row.get("value"):
                return row["value"].strip()
    except Exception:
        pass
    return default


def _books_ready(base):
    """True when the books can be read, False when they are not installed
    (a fact: nothing to post into), BooksUnreadable for anything else.

    It used to answer False for both, so an unreadable fin_journals read as
    "books not installed" and the movement was never booked -- and this
    handler fires once, on create, so nothing ever booked it later."""
    try:
        object_records.read_collection_records("fin_journals", base_dir=base)
        object_records.read_collection_records("fin_journal_lines", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return False
    except Exception as exc:
        raise BooksUnreadable(str(exc)[:160]) from exc
    return True


class BooksUnreadable(Exception):
    """The books are installed but could not be read."""


def _books_unreadable(exc, record_id):
    return {"ok": False, "skipped": "books unreadable; nothing was booked",
            "books_unreadable": str(exc), "record_id": record_id,
            "error": (f"The books could not be read ({exc}), so nothing was "
                        f"booked for {record_id}. This handler books once, when "
                        f"the record is created: post the journal by hand once "
                        f"the books are readable.")}


def _loss_amount_cents(move):
    """round(quantity * unit_cost_cents) -- Decimal, never float."""
    try:
        quantity = Decimal(str(move.get("quantity") or "0"))
        unit_cost = int(move.get("unit_cost_cents") or 0)
    except (InvalidOperation, ValueError):
        return 0
    if quantity <= 0 or unit_cost <= 0:
        return 0
    return int((quantity * unit_cost).to_integral_value(rounding=ROUND_HALF_UP))


def compose_for_move(base, move):
    """Compose the loss/variance journal for one stock move.

    action_apply_count writes at the storage level (never reaches the
    dispatcher) and composes its own variance journal with the SAME
    generated_from marker ("stock_moves/{id}"), so the two paths stay
    idempotent against each other whichever runs first."""
    reason = (move.get("reason") or "").strip()
    from_loc = (move.get("from_location_id") or "").strip()
    to_loc = (move.get("to_location_id") or "").strip()

    if reason in LOSS_REASONS:
        direction = "loss"
    elif reason == "adjustment" and from_loc and not to_loc:
        direction = "loss"       # count shortage
    elif reason == "adjustment" and to_loc and not from_loc:
        direction = "overage"    # count overage: the mirror
    elif reason == "sale" and from_loc:
        direction = "sale"
    else:
        return {"ok": True, "skipped": "not a loss event"}

    try:
        ready = _books_ready(base)
    except BooksUnreadable as exc:
        return _books_unreadable(exc, f"stock_moves/{move.get('id')}")
    if not ready:
        return {"ok": True, "skipped": "books not installed (fin_journals absent)"}

    inventory_acct = _setting(base, "inventory.journal.inventory_account")
    shrinkage_acct = _setting(base, "inventory.journal.shrinkage_account")
    if direction == "sale":
        # Deliberately NOT defaulted to shrinkage the way loss reasons are.
        # Goods sold are not goods lost, and routing cost of sales into a
        # shrinkage account would misstate the P&L in a way that still
        # balances -- the failure mode nobody notices. Either key works:
        # cogs_account reads naturally, sale_account fits the existing
        # per-reason override shape.
        loss_acct = (_setting(base, "inventory.journal.cogs_account")
                     or _setting(base, "inventory.journal.sale_account"))
    else:
        loss_acct = _setting(base, f"inventory.journal.{reason}_account", shrinkage_acct)
    if not inventory_acct or not loss_acct:
        # Loud, not silent (Corner Cup: a cafe recorded waste for weeks and
        # nothing said its books were not receiving any of it). The books
        # are installed, so an unmapped account is a gap somebody must
        # close: the result names the settings. The move itself stands --
        # stock keeping works without books.
        needed = []
        if not inventory_acct:
            needed.append("inventory.journal.inventory_account")
        if not loss_acct:
            needed.append("inventory.journal.cogs_account" if direction == "sale"
                          else f"inventory.journal.{reason}_account or "
                               f"inventory.journal.shrinkage_account")
        return {"ok": False, "skipped": "accounts unconfigured", "needs_settings": needed,
                "error": (f"Nothing was booked for stock move {move.get('id')}: set "
                          f"{' and '.join(needed)} in app_settings to accounts in the chart "
                          f"of accounts.")}

    amount = _loss_amount_cents(move)
    if amount <= 0:
        return {"ok": True, "skipped": "no stamped cost; nothing to book"}

    if direction == "sale":
        # The one entry a shop cannot do without: the cost of what left
        # the shelf stops being an asset and becomes an expense. Without
        # it every sale looks like pure margin.
        debit_acct, credit_acct = loss_acct, inventory_acct
        what = "Cost of goods sold"
    elif direction == "loss":
        debit_acct, credit_acct = loss_acct, inventory_acct
        what = f"Inventory {reason}" if reason in LOSS_REASONS else "Count shortage"
    else:
        debit_acct, credit_acct = inventory_acct, shrinkage_acct
        what = "Count overage"
    reference = (move.get("reference") or "").strip()
    description = f"{what}: product {move.get('product_id')} x {move.get('quantity')}"
    if reference:
        description += f" ({reference})"

    return object_finance.compose_posted_journal(
        base,
        generated_from=f"stock_moves/{move.get('id')}",
        date=str(move.get("occurred_at") or move.get("created_at") or "")[:10],
        description=description,
        lines=[
            {"account_id": debit_acct, "debit_cents": amount, "credit_cents": 0},
            {"account_id": credit_acct, "debit_cents": 0, "credit_cents": amount},
        ],
        owner_id=move.get("owner_id", ""),
        entity_id=move.get("entity_id", ""),
        actor=ACTOR,
    )


def EVENT(request):
    """Best-effort reaction: every failure returns a reason, never raises
    into the dispatcher."""
    # The dispatcher's payload carries the RAW action ("create"); the event
    # NAME uses the participle. Accept both (the lesson system_books learned
    # in production).
    action = str(request.get("action") or "")
    action = {"create": "created", "update": "updated", "delete": "deleted"}.get(action, action)
    if action != "created" or str(request.get("collection") or "") != "stock_moves":
        return {"ok": True, "skipped": "not a stock_moves create"}
    record_id = str(request.get("record_id") or "")
    if not record_id:
        return {"ok": True, "skipped": "no record id"}

    base = _base_dir()
    try:
        move = object_records.get_collection_record("stock_moves", record_id, base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "move gone"}
    try:
        return compose_for_move(base, move)
    except Exception as exc:  # never break the dispatcher
        return {"ok": False, "error": str(exc)[:200]}
