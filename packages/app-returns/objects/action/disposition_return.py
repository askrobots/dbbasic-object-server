"""action_disposition_return -- somebody opens the box and decides.

POST {shipment_id, lines: [{shipment_line_id, disposition, quantity,
      note?}], refund?: "full"|"partial"|"none", refund_cents?, today?}

This is the ONE place a return and its refund compose. Not because
combining them is tidy, but because separating them is how they drift: a
shop that restocks on Monday and refunds on Thursday, through two screens
with two audiences, eventually has restocked goods nobody paid back for
and refunds against goods still sitting in the returns bin. Both facts
come out of one human decision -- "this mug is fine, give her the money"
-- so both records come out of one call, and the RMA cannot be closed
with one half done.

**The parcel must be `received` first.** Dispositioning a shipment still
in transit is a guess about what is in a box nobody has opened. The
refusal names the status it found, because the usual cause is somebody
working ahead of the van rather than somebody doing something wrong.

**The RMA must still be `authorized`.** A declined authorization (the
return that turned out to be fraudulent before the parcel arrived) is not
refunded or restocked because the box turned up anyway; nor is one that
was only ever `requested`. An unreadable RMA collection refuses with 503
rather than reading as "no RMA", which is a path this action allows.

**Disposal is still a MOVE.** The tempting shortcut -- restocked goods
compose a move, binned ones compose nothing -- is exactly how shrinkage
hides: the units left inventory in a way somebody has to be able to
audit, and a system where "we threw it away" is the one outcome that
leaves no trace is a system whose loss reports are guaranteed to be
optimistic. So a disposal writes a real stock move with a real reason
(`damage` when the RMA says the customer received it damaged, `waste`
otherwise) leaving the location the goods were sold to, with no
destination, which is the loss shape hook_stock_moves already enforces.
The loss taxonomy in stock_moves v3 exists precisely so that "what
happened to it" is a fact rather than an adjustment nobody can explain.

**Where the goods move FROM.** The sale move sent these units to
shop.customer_location, so that is where they still are as far as the
ledger is concerned, and that is where the return move takes them from --
restock walks them back to the shelf with reason `return`, disposal takes
them out of the system entirely. plan/fulfillment-logistics-spec.md
sketches a returns STAGING location with a move on arrival and a second
move at disposition; that would need the arrival handler to compose stock
before anybody has decided what the goods are, which is the one thing
this slice must not do (system_return_posting deliberately touches no
stock at all). One move at the moment of the decision says the same thing
with half the rows and no intermediate state that lies while somebody is
at lunch. returns.stock_location and returns.customer_location override
the shop's settings for a shop that really does bench its returns
somewhere separate.

**A misconfigured location REFUSES here**, which is the opposite of what
system_order_fulfillment and system_receipt_posting do, and the
difference is deliberate. Those are event handlers reacting to a fact
that already happened: the parcel went, the pallet landed, and a missing
setting must not cost anybody that record -- they warn, and the event can
be replayed once the setting exists. This is a one-shot action that ENDS
in a terminal state; completing it with the moves silently missing would
destroy the only chance to record them, because a dispositioned shipment
never comes back for a second pass. Refusing is recoverable in five
seconds and losing the moves is not. A shop with no stock collection at
all is a different case -- nothing to move, not a misconfiguration -- and
proceeds with a note.

**The refund ceiling is NOT re-implemented here.** hook_refunds already
knows what a payment can give back (amount minus prior refunds, never a
bounced payment), and a second opinion about the same ceiling is a second
thing to get wrong. This action calls that hook in process with the
refund it is about to write and surfaces its refusal verbatim -- so the
number a customer is quoted comes from the same arithmetic whatever door
it arrived through -- then writes the record the hook handed back, stamped
invoice_id and all, because a trusted server-side write would otherwise
bypass the hook entirely.

`refund: none` is a first-class, SILENT outcome. A restocking-fee-only
return, a replacement instead of a refund, a goodwill restock: all
ordinary. Warning about them would teach operators to click past
warnings, which is expensive the day one matters.

**Idempotency is the property this object is judged on.** A dispositioned
shipment answers ok with a note and does nothing -- no second set of
moves, no second refund. Belt and braces behind that, each move carries
`returns/{shipment_id}:line/{line_id}` and a replay finds its own marker.
Two mechanisms because the failure they guard against is somebody's money
being sent back twice -- and neither held against a double click: both
are read before anything is written, so four overlapping clicks all found
the parcel `received` and no marker, and wrote four restocks and four
refunds. So the parcel is CLAIMED first (shipments.action_claim, a
compare-and-set through object_claims) and everything is read and decided
under the claim; a click that finds it held is answered 409 in_progress
with nothing written.
"""

import os
from datetime import date
from decimal import Decimal, InvalidOperation

import object_access
import object_claims
import object_collections
import object_execution
import object_ids
import object_lines
import object_records
import python_object_runtime

ACTOR = "action_disposition_return"

DISPOSITIONS = ("restock", "dispose")
REFUND_MODES = ("full", "partial", "none")

# Goods are on our dock and unjudged. Anything else is either too early
# (still with the customer or the carrier) or already done.
READY_STATUS = "received"
DONE_STATUS = "dispositioned"

# The only RMA state a disposition may act on: a granted offer. `requested`
# was never granted, and `declined` / `closed` are endings.
RMA_OPEN_STATUS = "authorized"


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _quantity(value):
    try:
        return Decimal(_text(value) or "0")
    except InvalidOperation:
        return None


def _number(value):
    return format(value.normalize(), "f")


def _cents(value):
    try:
        return int(_text(value) or "0")
    except ValueError:
        return 0


def _setting(base, key, default=""):
    """Duplicated on purpose, same as every other package that reads
    app_settings (docs/logic-decisions.md #4)."""
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings",
                                                          base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


def _call(object_id, payload, *, method="POST"):
    """Run another installed object in process. Returns (result, error);
    a missing object is an error string, never an exception."""
    try:
        runtime = python_object_runtime.PythonObjectRuntime()
        outcome = object_execution.execute_object(
            runtime,
            object_execution.ObjectExecutionRequest(
                object_id, method=method, payload=payload))
    except Exception as exc:
        return None, str(exc)[:200]
    if not outcome.ok:
        message = getattr(outcome.error, "message", "") if outcome.error else ""
        return None, _text(message)[:200] or f"{object_id} failed"
    return outcome.result, ""


class Unreadable(Exception):
    """A record this decision depends on cannot be read."""


def _unreadable(exc):
    return {"status": 503,
            "error": (f"Something this disposition decides from cannot be read "
                      f"right now ({exc}), so nothing was moved, refunded or "
                      f"closed. Try again in a moment.")}


def _rma_for(base, shipment_id, *, access):
    """The RMA that points at this parcel, or None when there is none.

    An unreadable RMA collection raises rather than reading as "no RMA":
    no RMA is a path this action supports (an inbound parcel raised by
    hand), so folding a read error into it would refund a return whose
    authorization may say `declined`.
    """
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records("return_authorizations", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return None
    except Exception as exc:
        raise Unreadable(f"return_authorizations: {str(exc)[:160]}") from exc
    # A declined RMA hidden from the caller would read as "no RMA", a path
    # that restocks and refunds: it refuses instead.
    matches = [row for row in rows if _text(row.get("shipment_id")) == shipment_id]
    access.refuse_if_fenced("return_authorizations", matches)
    return matches[0] if matches else None


def _lines_of(base, shipment_id, *, access):
    """What came back in this parcel. Unreadable raises: read as empty,
    every line the request named was refused as unknown."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records("shipment_lines", base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    except Exception as exc:
        raise Unreadable(f"shipment_lines: {str(exc)[:160]}") from exc
    # The parcel's lines cap what may be dispositioned: one hidden from the
    # caller refuses.
    lines = [row for row in rows if _text(row.get("shipment_id")) == shipment_id]
    access.refuse_if_fenced("shipment_lines", lines)
    return lines


def _order_line(base, order_line_id, *, access):
    """The sold line a returned line points at; raises Unreadable when it
    cannot be read, because pricing a refund off an empty line would
    quietly refund nothing for it."""
    if not order_line_id:
        return {}
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        line = object_records.get_collection_record("order_lines", order_line_id, base_dir=base)
    except object_records.RecordNotFoundError:
        return {}
    except Exception as exc:
        raise Unreadable(f"order line {order_line_id}: {str(exc)[:120]}") from exc
    # The refund is priced off this line: hidden from the caller, it refuses.
    access.refuse_if_fenced("order_lines", [line])
    return line


def _payment_for(base, order):
    """The payment this refund compensates.

    The order points at an invoice and payments point at the same invoice,
    which is the join app-shop's checkout leaves behind. The earliest
    non-bounced payment wins, deterministically, and splitting one refund
    across several payments is deliberately NOT built: it is a real case
    (a deposit plus a balance), it needs a rule about which money goes
    back first, and inventing that rule inside a returns action would be
    picking an accounting policy by accident. Until it exists, the
    operator raises the second refund by hand, which is visible.
    """
    invoice_id = _text(order.get("invoice_id"))
    if not invoice_id:
        return None
    try:
        # access: the shipment's own return, lines, order and refund, after the shipment was read through Access above
        payments = object_records.read_collection_records("payments",
                                                          base_dir=base)
    except object_collections.CollectionNotFoundError:
        return None
    except Exception as exc:
        # Not "no payment": that refusal tells the operator the order was
        # never paid, which an unreadable collection does not say.
        raise Unreadable(f"payments: {str(exc)[:160]}") from exc
    candidates = [row for row in payments
                  if _text(row.get("invoice_id")) == invoice_id
                  and _text(row.get("status") or "received") != "bounced"]
    candidates.sort(key=lambda row: (_text(row.get("received_on")),
                                     _text(row.get("id"))))
    return candidates[0] if candidates else None


def _refundable_for_lines(base, wanted, *, access):
    """What the customer actually paid for the units coming back.

    Line money plus the tax that was charged ON that line, computed by
    object_lines.line_amounts -- the one implementation order_totals uses
    to price a line in the first place -- applied to the returned
    quantity. So the unit price carries its modifier ("oat milk +60c"),
    the line discount comes off before tax, and a full refund of a whole
    line gives back exactly that line's total and tax. This used to be
    floor(quantity x unit_price) alone: a 20%-discounted mug was refunded
    at full price and a latte with a modifier was refunded short.

    Quantities are summed PER SHIPMENT LINE before pricing (see
    _aggregate), so one returned unit named twice is priced once, and a
    line split between restock and dispose is priced as the one line it
    is.

    Shipping is NOT refunded: the carriage was performed, the box really
    did travel, and a shop that wants to be more generous than that is
    making a commercial decision it should make explicitly with a partial
    refund of its own choosing.

    NOT decided here, and named so nobody mistakes the silence for a
    rule: what a full refund owes for money that lives on the ORDER rather
    than its lines -- a promotion code's basket discount (it is an invoice
    line, not an order_lines field) and tax charged once at order level
    (app-shop's checkout stamps orders.tax_cents and no per-line rate).
    Both need an owner decision about tax basis and order-total meaning;
    until then a full refund of a checkout order is the line money, and a
    shop refunding a promo-discounted order uses `partial`.
    """
    total = 0
    for order_line_id, quantity in _quantity_by_order_line(wanted).items():
        order_line = _order_line(base, order_line_id, access=access)
        amounts = object_lines.line_amounts({**order_line,
                                             "quantity": str(quantity)})
        total += amounts["line_total_cents"] + amounts["line_tax_cents"]
    return total


def _merge_entries(wanted):
    """One entry per (shipment line, disposition), quantities summed and
    notes joined, in first-seen order.

    So two entries saying "restock 1" of the same line compose ONE move of
    2, not a second move the idempotency marker would then skip -- and a
    line genuinely split ("2 back on the shelf, 1 in the bin") keeps one
    entry per disposition.
    """
    merged = {}
    for line, quantity, disposition, note in wanted:
        key = (line["id"], disposition)
        if key in merged:
            first, total, _same, notes = merged[key]
            merged[key] = (first, total + quantity, disposition,
                           "; ".join(n for n in (notes, note) if n))
        else:
            merged[key] = (line, quantity, disposition, note)
    return list(merged.values())


def _quantity_by_order_line(wanted):
    """Returned quantity per sold line, however many entries named it."""
    totals = {}
    for line, quantity, _disposition, _note in wanted:
        key = _text(line.get("order_line_id"))
        totals[key] = totals.get(key, Decimal(0)) + quantity
    return totals


def POST(request):
    base = _base_dir()
    shipment_id = _text(request.get("shipment_id"))
    if not shipment_id:
        return {"status": 400, "error": "shipment_id is required"}

    # Only someone the shipments API would let UPDATE this inbound parcel
    # may decide what is in it. Every write below -- the stock moves, the
    # refund, the closed RMA -- is a trusted server-side write, so this
    # object is the only gate; it used to let any signed-in user restock,
    # bin and refund anybody's return. Asked first, before even the
    # already-dispositioned answer (which names the refund); refused reads
    # exactly like missing.
    access = object_access.Access(request.get("_identity"), base_dir=base)
    try:
        shipment = access.get("shipments", shipment_id, action="update")
    except Exception:
        shipment = None
    if shipment is None:
        return {"status": 404, "error": f"No such shipment: {shipment_id}"}

    if _text(shipment.get("direction")) != "inbound":
        return {"status": 409,
                "error": ("That is an outbound shipment. Dispositioning is "
                          "what you do to goods that came BACK; a parcel on "
                          "its way to a customer has nothing to decide about "
                          "yet.")}

    # THE CLAIM, before the status, the lines or the moves are read. The
    # already-dispositioned answer below is observable state, and it was
    # the only guard: four clicks that all read the parcel as `received`
    # before any of them wrote all restocked it and all refunded it, and
    # hook_refunds' ceiling passed every one because each read the payment
    # before the others' refunds existed. Only the request holding the
    # claim decides; it is cleared by the status write that ends the
    # disposition, or released if the request ends any other way. A parcel
    # already dispositioned is answered without claiming anything.
    claim = ""
    if _text(shipment.get("status")) != DONE_STATUS:
        try:
            claim, shipment = object_claims.take("shipments", shipment_id,
                                                 base_dir=base, actor=ACTOR)
        except object_claims.Busy as busy:
            if _text(busy.row.get("status")) != DONE_STATUS:
                return object_claims.busy_answer("return", shipment_id)
            shipment = busy.row
        except object_records.RecordNotFoundError:
            return {"status": 404, "error": f"No such shipment: {shipment_id}"}
        except Exception as exc:
            return {"status": 503,
                    "error": (f"This parcel cannot be claimed right now "
                              f"({str(exc)[:120]}), so nothing was "
                              f"dispositioned. Try again in a moment.")}
    try:
        return _disposition(base, request, shipment, shipment_id, access)
    finally:
        if claim:
            object_claims.release("shipments", shipment_id, claim,
                                  base_dir=base, actor=ACTOR)


def _disposition(base, request, shipment, shipment_id, access):
    """Everything after the claim: read, decide, write.

    Being let update the parcel is not being let act on what it points
    at. A shipment's order_id, its lines' product_id and the order's
    invoice_id were whatever the parcel's writer typed: a registered user
    raised an inbound parcel of her own naming somebody else's order (or
    an order of her own whose invoice_id named somebody else's invoice),
    dispositioned it, and a refund came off that customer's payment and
    stock moved on that shop's products. Every write here is a trusted
    server-side write, so the order, the payment and each product are
    asked of `access` for update, and one the caller may not update reads
    exactly like none. (shipments.json and shipment_lines.json now require
    update on those pointers over the API, which does not reach rows
    written before it, or an order's invoice_id.)"""
    try:
        rma = _rma_for(base, shipment_id, access=access)
    except Unreadable as exc:
        return {"status": 503,
                "error": (f"The return authorization for this parcel cannot be "
                          f"read right now ({exc}), so whether it was declined "
                          f"is unknown and nothing was dispositioned. Try again "
                          f"in a moment.")}
    status = _text(shipment.get("status"))

    if status == DONE_STATUS:
        # The single most important behaviour in this object. A retried
        # request, a double-clicked button, a replayed queue entry: none of
        # them may move goods a second time or send a customer's money back
        # twice. Observable state, not a lock (docs/logic-decisions.md #7).
        return {"ok": True, "shipment_id": shipment_id,
                "return_id": _text((rma or {}).get("id")),
                "moved": 0, "refund_id": "",
                "refund_ref": _text((rma or {}).get("refund_ref")),
                "note": "this return was already dispositioned; nothing moved "
                        "and no second refund was issued"}

    rma_status = _text((rma or {}).get("status"))
    if rma is not None and rma_status != RMA_OPEN_STATUS:
        # Checked before a single move or refund is composed. A DECLINED
        # RMA is the documented ending for a return that turned out to be
        # fraudulent after the label went out; the parcel arriving anyway
        # does not un-decline it. This used to restock and refund it, and
        # only then fail to close the RMA (declined -> closed is not a
        # legal move) -- an error reported after everything had happened.
        return {"status": 409,
                "return_id": _text(rma.get("id")),
                "status_of_return": rma_status,
                "error": (f"The return authorization for this parcel is "
                          f"{rma_status or 'blank'}, not authorized, so no goods "
                          f"move and no money goes back against it. Receive "
                          f"the parcel into stock (or send it back) by hand if "
                          f"it really is ours to keep.")}

    if status != READY_STATUS:
        return {"status": 409,
                "error": (f"This return is {status}, not received. Goods have "
                          f"to be physically on the dock before anybody can "
                          f"say what they are -- dispositioning a parcel still "
                          f"in transit is a guess about the contents of a box "
                          f"nobody has opened.")}

    try:
        lines = {row["id"]: row for row in _lines_of(base, shipment_id, access=access)}
    except Unreadable as exc:
        return _unreadable(exc)
    requested = request.get("lines")
    blockers = {"unknown_lines": [], "over_disposition": [],
                "bad_quantities": [], "bad_disposition": [], "refund": ""}

    wanted = []
    # What earlier entries of THIS request already claimed of each line.
    # The cap is a running one: the same shipment line named twice used to
    # pass the came-back check once per entry, and the full refund was then
    # priced per entry -- one returned mug refunded twice.
    claimed = {}
    if not isinstance(requested, list) or not requested:
        blockers["bad_quantities"].append(
            {"shipment_line_id": "",
             "reason": "name what each returned line is: there is deliberately "
                       "no default, because guessing restock would put damaged "
                       "goods back on the shelf and guessing dispose would bin "
                       "sellable stock"})
    else:
        for entry in requested:
            if not isinstance(entry, dict):
                blockers["bad_quantities"].append(
                    {"shipment_line_id": "", "reason": "line is not an object"})
                continue
            line_id = _text(entry.get("shipment_line_id"))
            if line_id not in lines:
                blockers["unknown_lines"].append(line_id)
                continue
            disposition = _text(entry.get("disposition"))
            if disposition not in DISPOSITIONS:
                blockers["bad_disposition"].append(
                    {"shipment_line_id": line_id,
                     "disposition": disposition,
                     "reason": f"expected one of {', '.join(DISPOSITIONS)}"})
                continue
            quantity = _quantity(entry.get("quantity"))
            if quantity is None or quantity <= 0:
                blockers["bad_quantities"].append(
                    {"shipment_line_id": line_id,
                     "quantity": _text(entry.get("quantity")),
                     "reason": "a disposition must name a positive quantity"})
                continue
            came_back = _quantity(lines[line_id].get("quantity")) or Decimal(0)
            already = claimed.get(line_id, Decimal(0))
            if already + quantity > came_back:
                blockers["over_disposition"].append({
                    "shipment_line_id": line_id,
                    "description": _text(lines[line_id].get("description")),
                    "came_back": _number(came_back),
                    "asked_for": _number(already + quantity),
                })
                continue
            claimed[line_id] = already + quantity
            wanted.append((lines[line_id], quantity, disposition,
                           _text(entry.get("note"))))
        wanted = _merge_entries(wanted)

    refund_mode = _text(request.get("refund")) or "none"
    if refund_mode not in REFUND_MODES:
        blockers["refund"] = (f"Unknown refund {refund_mode!r}; expected one "
                              f"of {', '.join(REFUND_MODES)}.")

    # --- locations, checked BEFORE anything is written -------------------
    # Not installed is a fact (nothing to move); unreadable is an unknown.
    # Read as "not installed", a transient read error closed the return
    # with its moves silently missing -- the outcome this action exists to
    # refuse, because a dispositioned parcel never comes back.
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        moves = object_records.read_collection_records("stock_moves", base_dir=base)
        stock_installed = True
    except object_collections.CollectionNotFoundError:
        moves, stock_installed = [], False
    except Exception as exc:
        return _unreadable(Unreadable(f"stock_moves: {str(exc)[:160]}"))
    # The moves already composed for this parcel are its idempotency
    # markers: one hidden from the caller refuses rather than moving the
    # same goods twice.
    access.refuse_if_fenced("stock_moves", [
        move for move in moves if f"returns/{shipment_id}:" in _text(move.get("reference"))])

    from_location = (_setting(base, "returns.customer_location")
                     or _setting(base, "shop.customer_location"))
    to_location = (_setting(base, "returns.stock_location")
                   or _setting(base, "shop.stock_location"))
    movable = [entry for entry in wanted
               if _text(entry[0].get("product_id"))]
    if stock_installed:
        for product_id in sorted({_text(entry[0].get("product_id")) for entry in movable}):
            try:
                product = access.get("products", product_id, action="update")
            except Exception:
                product = None
            if product is None:
                blockers["bad_quantities"].append(
                    {"shipment_line_id": "",
                     "reason": (f"product {product_id} is not one you may move stock "
                                f"for, so nothing was restocked or written off")})
    if stock_installed and movable and not from_location:
        blockers["bad_quantities"].append(
            {"shipment_line_id": "",
             "reason": "shop.customer_location (or returns.customer_location) "
                       "is not configured, so there is nowhere for these goods "
                       "to come back FROM; refusing rather than closing the "
                       "return with its moves silently missing, because a "
                       "dispositioned shipment never comes back for a second "
                       "pass"})
    if (stock_installed and not to_location
            and any(entry[2] == "restock" for entry in movable)):
        blockers["bad_quantities"].append(
            {"shipment_line_id": "",
             "reason": "shop.stock_location (or returns.stock_location) is not "
                       "configured, so a restock has no shelf to go back to; "
                       "refusing rather than closing the return with its moves "
                       "silently missing"})

    # --- the refund, priced and CHECKED before any goods move ------------
    refund_record = None
    refund_amount = 0
    if refund_mode != "none" and not any(blockers.values()):
        try:
            # access: the shipment's own return, lines, order and refund, after the shipment was read through Access above
            order = object_records.get_collection_record(
                "orders", _text(shipment.get("order_id")), base_dir=base)
        except Exception:
            order = {}
        if order and not access.can("update", "orders", order):
            order = {}  # refused reads exactly like no order: nothing to refund
        unpriceable = ""
        if refund_mode == "full":
            try:
                refund_amount = _refundable_for_lines(base, wanted, access=access)
            except Unreadable as exc:
                refund_amount, unpriceable = 0, str(exc)
        else:
            refund_amount = _cents(request.get("refund_cents"))
        if unpriceable:
            blockers["refund"] = (
                f"What the customer paid for these goods cannot be read right "
                f"now ({unpriceable}), so no refund was priced and nothing has "
                f"been dispositioned. Try again in a moment.")
        elif refund_amount <= 0:
            blockers["refund"] = (
                "A refund of nothing is not a refund: pass refund_cents for a "
                "partial, or refund: none if no money is going back (which is "
                "a perfectly ordinary outcome and needs no excuse).")
        else:
            try:
                payment = _payment_for(base, order)
            except Unreadable as exc:
                return _unreadable(exc)
            if payment is not None and not access.can("update", "payments", payment):
                payment = None
            if payment is None:
                blockers["refund"] = (
                    "No payment on this order to refund against. Money can "
                    "only go back the way it came, so a refund needs the "
                    "payment it compensates -- an unpaid order is corrected "
                    "by amending the invoice, not by refunding it.")
            else:
                candidate = {
                    "id": object_ids.new_uuid4(),
                    "payment_id": payment["id"],
                    "amount_cents": str(refund_amount),
                    "reason": (f"Return {_text((rma or {}).get('id'))} "
                               f"({_text((rma or {}).get('reason')) or 'return'})"
                               ).strip(),
                    "refunded_on": (_text(request.get("today"))
                                    or date.today().isoformat()),
                    "owner_id": _text(shipment.get("owner_id")),
                }
                # DEFER to the existing ceiling rather than growing a second
                # opinion about it. A trusted server-side write bypasses
                # hooks, so the hook is asked explicitly and its answer --
                # refusal or stamped record -- is what happens next.
                verdict, error = _call("hook_refunds",
                                       {"action": "create",
                                        "collection": "refunds",
                                        "record": candidate},
                                       method="BEFORE_WRITE")
                if error:
                    blockers["refund"] = (
                        f"The refund gate could not be consulted ({error}), so "
                        f"no money is going anywhere and nothing has been "
                        f"dispositioned. Refunds are app-payments' arithmetic "
                        f"and this action refuses to guess at it.")
                elif isinstance(verdict, dict) and verdict.get("error"):
                    # Surfaced verbatim: the customer must be quoted the same
                    # number whichever door the refund came through.
                    blockers["refund"] = _text(verdict.get("error"))
                elif isinstance(verdict, dict) and isinstance(verdict.get("record"), dict):
                    refund_record = verdict["record"]
                else:
                    refund_record = candidate

    if any(blockers.values()):
        return {"status": 409,
                "error": "This return cannot be dispositioned yet.",
                **blockers}

    # --- the goods ---------------------------------------------------------
    reason_of_return = _text((rma or {}).get("reason"))
    when = _text(request.get("today")) or date.today().isoformat()
    existing = [_text(move.get("reference")) for move in moves]
    moved = 0
    composed = []
    # A line split between restock and dispose gets one move per half, so
    # its marker names the disposition; an unsplit line keeps the marker it
    # always had, so a replay of a disposition written before this finds
    # its own moves.
    dispositions_of = {}
    for line, _quantity_, disposition, _note in wanted:
        dispositions_of.setdefault(line["id"], set()).add(disposition)
    for line, quantity, disposition, note in wanted:
        product_id = _text(line.get("product_id"))
        if not product_id or not stock_installed:
            # A service, a free-text line, or a shop with no stock app: there
            # was never anything on a shelf to put back or to bin.
            composed.append({"shipment_line_id": line["id"],
                             "disposition": disposition,
                             "quantity": _number(quantity), "moved": False})
            continue
        marker = f"returns/{shipment_id}:line/{line['id']}"
        if len(dispositions_of[line["id"]]) > 1:
            marker = f"{marker}/{disposition}"
        if any(marker in reference for reference in existing):
            composed.append({"shipment_line_id": line["id"],
                             "disposition": disposition,
                             "quantity": _number(quantity), "moved": False})
            continue
        move = {
            "id": object_ids.new_uuid4(),
            "product_id": product_id,
            "from_location_id": from_location,
            "quantity": _number(quantity),
            "reference": f"{marker} {disposition}".strip(),
            "occurred_at": when,
            "owner_id": _text(shipment.get("owner_id")),
            "entity_id": _text(shipment.get("entity_id")),
        }
        if disposition == "restock":
            move["to_location_id"] = to_location
            move["reason"] = "return"
        else:
            # A loss move: from a real location, to nowhere. `damage` when
            # the customer told us it arrived broken -- that is a different
            # argument (with a carrier or a supplier) than something we
            # simply cannot resell.
            move["reason"] = "damage" if reason_of_return == "damaged" else "waste"
        if note:
            move["reference"] = f"{move['reference']} {note}"[:300]
        # access: the shipment's own return, lines, order and refund, after the shipment was read through Access above
        object_records.create_collection_record("stock_moves", move,
                                                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "stock_moves"))
        existing.append(marker)
        moved += 1
        composed.append({"shipment_line_id": line["id"],
                         "disposition": disposition,
                         "quantity": _number(quantity),
                         "reason": move["reason"], "moved": True})

    # --- the money ---------------------------------------------------------
    refund_id = ""
    refund_ref = ""
    if refund_record is not None:
        # access: the shipment's own return, lines, order and refund, after the shipment was read through Access above
        object_records.create_collection_record("refunds", refund_record,
                                                base_dir=base, actor=ACTOR, row_check=access.row_check("create", "refunds"))
        refund_id = _text(refund_record.get("id"))
        refund_ref = f"refunds/{refund_id}"

    # --- the paperwork, last: statuses follow facts, never lead them -------
    # The claim is cleared by the same write that closes the parcel.
    object_records.update_collection_record(
        "shipments", shipment_id, {"status": DONE_STATUS, "action_claim": ""},
        base_dir=base, actor=ACTOR, preserve_read_only=True, row_check=access.row_check("update", "shipments"))

    return_id = ""
    if rma:
        return_id = rma["id"]
        patch = {"status": "closed"}
        if refund_ref:
            patch["refund_ref"] = refund_ref
        # access: the shipment's own return, lines, order and refund, after the shipment was read through Access above
        object_records.update_collection_record(
            "return_authorizations", return_id, patch,
            base_dir=base, actor=ACTOR, row_check=access.row_check("update", "return_authorizations"))

    result = {"ok": True, "shipment_id": shipment_id, "return_id": return_id,
              "status_of_shipment": DONE_STATUS,
              "status_of_return": "closed" if rma else "",
              "lines": len(composed), "dispositions": composed,
              "moved": moved, "refund": refund_mode,
              "refund_id": refund_id, "refund_ref": refund_ref,
              "refund_cents": str(refund_amount) if refund_id else "0",
              "date": when}
    if not stock_installed:
        result["note"] = ("stock is not installed, so nothing moved; the "
                          "return is closed and any refund stands")
    elif not rma:
        result["note"] = ("no return authorization points at this shipment, so "
                          "only the shipment was closed -- the goods and the "
                          "money are recorded either way")
    return result
