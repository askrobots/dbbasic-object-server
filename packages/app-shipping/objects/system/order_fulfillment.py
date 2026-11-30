"""system_order_fulfillment -- the box left, so the shelf is lighter and
the order says so.

HANDLES shipments and shipment_lines writes. Two jobs, both of them reads
turned into facts:

**Stock moves when goods physically move.** One `sale` move PER SHIPMENT
LINE at the moment a shipment reaches `shipped`, from shop.stock_location
to shop.customer_location. Per line rather than per shipment because a
level is a fold over moves per product, and per order rather than per
line was only ever right while an order could not be split -- the whole
point of the shipment noun is that it can.

**The order's status is derived, never set.** Some of the ordered quantity
on shipped-or-beyond shipments is `partial`; all of it is `shipped`; all of
it delivered is `delivered`; a lost or returned parcel does not count, so an
order can go back from `shipped` to `partial`, or to `processing` when no
parcel reached the customer at all (docs/logic-decisions.md #1: the QUANTITIES on
shipment lines are the facts, the order's status is a read of them). A
human never types `partial` and no surface computes it at read time; it is
stored, so the order list, the pick list and a report cannot disagree.

Placement follows docs/logic-decisions.md #6 -- a REACTION, post-commit,
best-effort, never blocking the write that triggered it. A warehouse that
cannot record a stock move must still be able to send the parcel; the
discrepancy is visible and fixable, whereas a refused shipment is a
customer waiting for goods that are sitting in a box by the door.

Idempotency by provenance (#7): each move is stamped
`shipments/{shipment_id}:line/{line_id}` in its reference, PER LINE. A
replayed event -- and events are replayed here, by design: the change
dispatcher promises at-least-once (object_change_dispatch.py) -- finds its
own marker and moves nothing. Per line and not per shipment because a
shipment can gain a line while still open, and a shipment-level marker
would silently skip the goods added after the first pass.

**The handover date is stamped here too**, and only when it is blank. A
shipment reaching `shipped` IS the handover, so shipped_on is a fact about
that moment (#1) -- and until the carrier slice needed it, nothing in the
box ever wrote it, so every shipment the shop's own automation raised
carried a blank date and site_manifest, which keys on it, would have printed
an empty page for a morning's real work. An operator-typed date is never
overwritten: somebody backdating a parcel knows something this handler does
not.

**The sale move carries its cost.** This handler writes at storage level,
so hook_stock_moves -- which stamps unit_cost_cents on a move written over
HTTP -- never sees it (doctrine #9: a storage-level writer performs its
own reactions). Each sale move is therefore stamped here with the same
valuation the hook uses: the moving weighted average of what is on the
shelf (object_stock.average_cost_for_product), read BEFORE the move joins
the log, falling back to the product's standard cost_cents when no priced
stock was ever bought (a known answer). Without it the move landed
costless, system_stock_books skipped it as "no stamped cost", and cost of
goods never booked on a real sale -- every sale read as pure margin and
the inventory asset never came down.

**An average that cannot be READ is not "no average".** This handler used
to fall back to the standard cost then too, which wrote a planning figure
somebody typed (500) down as the cost of goods bought at 800, for good --
the stamp is a point-in-time fact, nothing ever re-costs it, and nothing
said it was a guess. hook_stock_moves refuses that sale outright; a
reaction cannot refuse a parcel that has already left, so the move is
still written (the shelf really is lighter) but with NO cost, the marker
UNCOSTED_MARKER in its reference, and its id under `uncosted_moves` with a
`warning` in this handler's result (which the execution log keeps). No
cost of goods is booked for it: a visible gap somebody can book by hand
at the real cost, rather than a wrong number nobody looks at again.

**A ledger that cannot be read is not a ledger that is not installed.**
An installed stock_moves or shipment_lines that fails to read used to be
taken for "stock not installed; nothing to move", so the parcel left and
the shelf never got lighter with nothing saying so. Without the ledger the
per-line markers cannot be checked, so no move is written (a replay could
otherwise move the goods twice); the result carries `stock_unreadable`
and a `warning`, the order keeps the status it had, and the next event for
the shipment moves the goods once the ledger reads again.

Missing settings do not cost anybody a shipment. If shop.stock_location is
unconfigured the parcel still ships, the order status still derives, and
the gap is reported in `warning` -- the same posture the payment-side
handler this one took the stock work over from has always had.
"""

import os
from datetime import date
from decimal import Decimal, InvalidOperation

import object_collections
import object_ids
import object_records
import object_stock

HANDLES = [
    "shipments.record.created",
    "shipments.record.updated",
    "shipment_lines.record.created",
]

ACTOR = "system_order_fulfillment"

# Appended to a sale move's reference when the average cost could not be
# read, so the gap is on the move itself (module docstring).
UNCOSTED_MARKER = "[uncosted: its cost could not be read]"


class CostUnreadable(Exception):
    """The weighted average could not be computed: an unknown, not zero."""


class LedgerUnreadable(Exception):
    """An installed collection the stock move decides from could not be
    read: an unknown, not "nothing to move"."""

# The box is with a courier or a customer: the goods have left the shelf.
SHIPPED_ONWARD = {"shipped", "in_transit", "delivered"}

# Never reached the customer -- the order still owes those goods, so these
# shipments' lines count for nothing when deriving what has been fulfilled.
NOT_DELIVERED_STATUSES = {"lost", "returned_to_sender"}

# An order in one of these is not something fulfillment may touch: a draft
# is not a commitment and a cancelled order must not quietly come back to
# life because somebody shipped against it by mistake.
UNTOUCHABLE_ORDER_STATUSES = {"draft", "cancelled"}


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _quantity(value):
    """Decimal, never a bare float -- quantities may be fractional."""
    try:
        return Decimal(_text(value) or "0")
    except InvalidOperation:
        return Decimal(0)


def _number(value):
    return format(value.normalize(), "f")


def _setting(base, key, default=""):
    """Duplicated on purpose, same as every other package that reads
    app_settings: there is no shared settings module in this codebase yet,
    and inventing one for a fourth copy is the layer this house rule
    (docs/logic-decisions.md #4) says to wait on."""
    try:
        for row in object_records.read_collection_records("app_settings",
                                                          base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


def _shipment_for(request, base):
    """The shipment this event is about, whichever collection fired it.

    A shipment_lines event names a line; the thing that matters is its
    parent, because a line added to an already-shipped shipment is goods
    that still have to leave the shelf.

    Both the record itself and a bare record_id are accepted: the HTTP
    dispatcher and the change-log dispatcher both send record_id, while an
    operator poking this by hand (or a sibling handler calling it in
    process) has the row already.
    """
    collection = _text(request.get("collection"))
    record = request.get("record")
    record_id = _text(request.get("record_id") or request.get("id"))

    if collection == "shipment_lines":
        line = record if isinstance(record, dict) and record.get("id") else None
        if line is None and record_id:
            try:
                line = object_records.get_collection_record(
                    "shipment_lines", record_id, base_dir=base)
            except Exception:
                return None
        if not line:
            return None
        record_id = _text(line.get("shipment_id"))
        record = None

    if isinstance(record, dict) and record.get("id") and collection != "shipment_lines":
        # Re-read rather than trust the payload: an event carrying a stale
        # copy (dispatched from the change log, minutes later) must not make
        # this handler act on a status the shipment has since moved past.
        record_id = _text(record.get("id"))

    if not record_id:
        return None
    try:
        return object_records.get_collection_record("shipments", record_id,
                                                    base_dir=base)
    except Exception:
        return None


def _ledger(collection, base):
    """Every row of `collection`, None only when it is not installed (a
    fact: there is no such ledger), LedgerUnreadable for anything else."""
    try:
        return object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return None
    except Exception as exc:
        raise LedgerUnreadable(f"{collection}: {str(exc)[:160]}") from exc


def _lines_of(base, shipment_id):
    rows = _ledger("shipment_lines", base) or []
    return [row for row in rows if _text(row.get("shipment_id")) == shipment_id]


def _sale_unit_cost(base, product_id):
    """What one unit leaving the shelf is carried at, as hook_stock_moves
    stamps it for an HTTP-written sale: the weighted average on hand, else
    the product's standard cost, else "" (stock_books then skips it with a
    reason rather than this handler inventing a valuation).

    Raises CostUnreadable when the average could not be read: the hook
    refuses there, and falling back to the standard cost would stamp a
    guess as the fact (module docstring)."""
    try:
        average = object_stock.average_cost_for_product(product_id, base_dir=base)
    except Exception as exc:
        raise CostUnreadable(str(exc)[:160]) from exc
    if average:
        return str(average)
    try:
        product = object_records.get_collection_record("products", product_id,
                                                       base_dir=base)
    except (object_records.RecordNotFoundError,
            object_records.InvalidRecordIdError):
        return ""                  # no such product: nothing to cost it at
    except Exception as exc:
        raise CostUnreadable(str(exc)[:160]) from exc
    return _text(product.get("cost_cents"))


def _move_stock(base, shipment, order, moves):
    """One sale move per line, idempotent per line by provenance marker.

    Returns (moved, skipped_reason, uncosted_move_ids). `moves` is the
    already-read stock_moves log, or None when the collection does not
    exist at all (a shop selling services and downloads has nothing to
    move and is not broken).
    """
    if moves is None:
        return 0, "stock not installed; nothing to move", []

    # Drop-shipped goods never sat on our shelf. The vendor posted them
    # straight to the customer, and the parcel is recorded here so the
    # customer can be told and the order can complete -- but decrementing
    # our own stock for it would invent a movement that never happened,
    # and every count from then on would disagree with the room.
    #
    # `fulfillment_source` is read off the ORDER rather than the shipment
    # because it is a property of how the sale is being met, not of one
    # parcel: a part-drop-shipped order would still be answered honestly
    # by splitting it into two orders, which is what the linked-order
    # model already does.
    if _text(order.get("fulfillment_source")) == "dropship":
        return 0, "drop-shipped: the goods never touched our shelf", []

    from_location = _setting(base, "shop.stock_location")
    to_location = _setting(base, "shop.customer_location")
    existing = [_text(move.get("reference")) for move in moves]

    moved = 0
    warning = ""
    uncosted = []
    today = _text(shipment.get("shipped_on")) or date.today().isoformat()
    # What has already left the shelf for each order line, by any path: an
    # earlier shipment's moves and app-counter's hand-over or remake moves
    # (object_reservations.moved_by_line, the fold the stock holds use). A
    # counter sale handed over and THEN shipped by shop_fulfillment's auto
    # path must not leave the shelf twice (the Corner Cup finding).
    import object_reservations
    already = object_reservations.moved_by_line(moves, _ledger("shipment_lines", base) or [])
    ordered = {}
    try:
        for row in object_records.read_collection_records("order_lines", base_dir=base):
            if _text(row.get("order_id")) == _text(order.get("id")):
                ordered[_text(row.get("id"))] = _quantity(row.get("quantity"))
    except object_collections.CollectionNotFoundError:
        pass
    except Exception as exc:
        raise LedgerUnreadable(f"order_lines: {str(exc)[:160]}") from exc
    for line in _lines_of(base, shipment["id"]):
        product_id = _text(line.get("product_id"))
        if not product_id:
            continue                      # a service never sat on a shelf
        marker = f"shipments/{shipment['id']}:line/{line['id']}"
        if any(marker in reference for reference in existing):
            continue                      # this line already moved
        if not from_location:
            warning = ("shop.stock_location is not configured, so nothing "
                       "left the shelf; the shipment still stands")
            break
        quantity = _quantity(_text(line.get("quantity")) or "1")
        order_line_id = _text(line.get("order_line_id"))
        if order_line_id in ordered:
            left = ordered[order_line_id] - already.get(order_line_id, Decimal(0))
            quantity = min(quantity, max(left, Decimal(0)))
            if quantity <= 0:
                continue                  # handed over at the counter already
        move = {
            "id": object_ids.new_uuid4(),
            "product_id": product_id,
            "from_location_id": from_location,
            "to_location_id": to_location,
            "quantity": _number(quantity),
            "reason": "sale",
            "reference": f"{marker} {_text(order.get('number'))}".strip(),
            "occurred_at": today,
            "owner_id": _text(shipment.get("owner_id")),
            "entity_id": _text(shipment.get("entity_id")),
        }
        try:
            unit_cost = _sale_unit_cost(base, product_id)
        except CostUnreadable:
            unit_cost = ""
            move["reference"] = f"{move['reference']} {UNCOSTED_MARKER}"
            uncosted.append(move["id"])
        if unit_cost:
            move["unit_cost_cents"] = unit_cost
        object_records.create_collection_record(
            "stock_moves", move, base_dir=base, actor=ACTOR)
        existing.append(marker)
        if order_line_id:
            already[order_line_id] = already.get(order_line_id, Decimal(0)) + quantity
        moved += 1
    if uncosted and not warning:
        warning = (f"{len(uncosted)} sale move(s) could not be costed: the "
                   f"weighted average (or the product) could not be read, so "
                   f"they were "
                   f"written without a cost and no cost of goods was booked "
                   f"for them. Book it by hand at the real cost; the moves "
                   f"carry {UNCOSTED_MARKER} in their reference.")
    return moved, warning, uncosted


def _derive_order_status(base, order):
    """What the shipment lines say this order's status is.

    Returns "" when the facts say nothing yet (nothing shipped), so the
    order is left exactly as a human last set it rather than being dragged
    backwards by a machine that knows less than they do.
    """
    try:
        order_lines = [line for line in object_records.read_collection_records(
            "order_lines", base_dir=base)
            if _text(line.get("order_id")) == order["id"]]
    except Exception:
        return ""
    if not order_lines:
        return ""

    try:
        shipments = [row for row in object_records.read_collection_records(
            "shipments", base_dir=base)
            if _text(row.get("order_id")) == order["id"]
            and _text(row.get("direction")) != "inbound"]
    except Exception:
        return ""

    counted = {row["id"]: _text(row.get("status")) for row in shipments
               if _text(row.get("status")) not in NOT_DELIVERED_STATUSES}
    # Every parcel that left was lost or came back: nothing has reached the
    # customer, so an order that SAYS goods left goes back to the pick
    # queue. "" (leave it alone) is only right when nothing ever shipped --
    # returning it here used to leave the order at `shipped` with all of
    # its goods still owed, in no queue at all.
    regress = "processing" if _text(order.get("status")) in ("partial", "shipped") else ""
    if not counted:
        return regress

    try:
        all_lines = _ledger("shipment_lines", base) or []
    except LedgerUnreadable:
        # Lines that cannot be read are not "nothing shipped": deriving from
        # them would send a shipped order back to the pick queue.
        return ""
    shipped_lines = [line for line in all_lines
                     if counted.get(_text(line.get("shipment_id")), "")
                     in SHIPPED_ONWARD]

    shipped_by_line = {}
    for line in shipped_lines:
        key = _text(line.get("order_line_id"))
        shipped_by_line[key] = shipped_by_line.get(key, Decimal(0)) + \
            _quantity(line.get("quantity"))

    total_shipped = sum(shipped_by_line.values(), Decimal(0))
    if total_shipped <= 0:
        return regress

    everything = all(
        shipped_by_line.get(line["id"], Decimal(0)) >= _quantity(line.get("quantity"))
        for line in order_lines)
    if not everything:
        return "partial"

    # Everything is on a shipment that has left. "delivered" is the further
    # claim that every one of those shipments arrived -- never inferred from
    # "it has been a while", which is how systems learn to lie about parcels.
    if all(status == "delivered" for status in counted.values()):
        return "delivered"
    return "shipped"


def EVENT(request):
    base = _base_dir()
    shipment = _shipment_for(request, base)
    if not shipment:
        return {"ok": True, "skipped": "no shipment in the event"}

    if _text(shipment.get("direction")) == "inbound":
        # A return has not decided whether it is restock or waste yet, and
        # guessing would put damaged goods back on the shelf. The
        # disposition flow is a later slice, deliberately absent.
        return {"ok": True, "skipped": "inbound shipments are dispositioned "
                                       "by hand, not by this handler",
                "shipment_id": shipment["id"]}

    try:
        order = object_records.get_collection_record(
            "orders", _text(shipment.get("order_id")), base_dir=base)
    except Exception:
        return {"ok": True, "skipped": "no order for this shipment",
                "shipment_id": shipment["id"]}

    order_status = _text(order.get("status"))
    if order_status in UNTOUCHABLE_ORDER_STATUSES:
        return {"ok": True, "skipped": f"order is {order_status}",
                "shipment_id": shipment["id"], "order_id": order["id"]}

    result = {"ok": True, "shipment_id": shipment["id"], "order_id": order["id"],
              "moved": 0}

    if _text(shipment.get("status")) in SHIPPED_ONWARD:
        if not _text(shipment.get("shipped_on")):
            # The handover date, stamped at the moment we observe the handover
            # (docs/logic-decisions.md #1 -- a fact about a moment). Nothing
            # stamped it before, which meant the field was blank on every
            # shipment the shop's own automation raised, and a manifest keyed
            # on it printed an empty page. Only when blank: an operator who
            # typed a date knows something this handler does not, and a
            # backdated shipment must keep the day it actually went. The write
            # re-fires this handler once through the change dispatcher; the
            # second pass finds the date set and the provenance markers
            # already there, so it writes nothing and stops.
            today = _text(request.get("today")) or date.today().isoformat()
            try:
                object_records.update_collection_record(
                    "shipments", shipment["id"], {"shipped_on": today},
                    base_dir=base, actor=ACTOR)
                shipment["shipped_on"] = today
                result["shipped_on"] = today
            except Exception as exc:
                # The parcel still went; a date we could not write is a gap
                # to see, not a shipment to refuse.
                result["shipped_on_error"] = str(exc)[:200]
        try:
            moves = _ledger("stock_moves", base)
            moved, warning, uncosted = _move_stock(base, shipment, order, moves)
        except LedgerUnreadable as exc:
            # Installed but unreadable is not "stock not installed". The
            # per-line markers cannot be checked, so a move written now could
            # take the same goods off the shelf twice; none is written, and
            # the result says so. The parcel still ships. The next event for
            # this shipment (any edit to it, or a replay) moves the goods
            # once the ledger reads again.
            moved, uncosted = 0, []
            result["stock_unreadable"] = str(exc)
            warning = (f"The stock for this shipment did not move: {exc}. "
                       f"The shipment still stands; once the ledger can be "
                       f"read, re-save the shipment (or replay its event) "
                       f"and its lines will move exactly once.")
        result["moved"] = moved
        if uncosted:
            result["uncosted_moves"] = uncosted
        if warning:
            # The parcel stands and the gap is visible, which is the right
            # way round: a missing setting must not cost a customer their
            # goods, and an invisible discrepancy is the one nobody fixes.
            result["warning"] = warning

    derived = _derive_order_status(base, order)
    result["order_status"] = order_status
    if derived and derived != order_status:
        try:
            object_records.update_collection_record(
                "orders", order["id"], {"status": derived},
                base_dir=base, actor=ACTOR)
            result["order_status"] = derived
            result["order_status_changed"] = True
        except Exception as exc:
            # A ladder that refuses the derived move is a real answer, not a
            # crash: say so and leave the order where a human put it.
            result["order_status_error"] = str(exc)[:200]
    return result


# EVENT is the verb the change dispatcher calls handlers with (see
# object_change_dispatch); POST stays as an alias so an operator can poke
# the handler by hand over HTTP. The alias is not decoration -- a handler
# shipped with only POST silently matched nothing in production once, and
# every handler in this house has carried both ever since.
POST = EVENT
