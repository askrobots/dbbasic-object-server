"""action_authorize_return -- saying yes, in writing, with a deadline.

POST {order_id, lines: [{order_line_id, quantity}], reason, reason_note?,
      expires_days?, today?}

Two records come out of one decision: a return_authorizations row that
says WHO agreed and until WHEN, and an INBOUND shipment in `authorized`
carrying the lines the customer may send back. They are two records
because they are two different facts -- the offer and the parcel -- and
the parcel is the same noun that has always carried goods in this system,
with the sign reversed (plan/fulfillment-logistics-spec.md: "an RMA IS an
inbound shipment"). Building a second returns-lines collection would only
produce a table that could disagree with shipment_lines about what is in
the box, and the disagreement would surface on the day somebody counts.

Nothing is un-shipped. The outbound shipment stays exactly as it is: it
is a true statement about what left the building on a particular day, and
it stays true whatever comes back afterwards (docs/logic-decisions.md
#3). Everything about this return is therefore additive -- a new
document pointing at the old one.

Every blocker is reported TOGETHER, checkout-style. The person doing this
is usually on the phone to the customer, and revealing one problem at a
time is how a screen gets abandoned in favour of "just send it back and
we'll sort it out", which is the exact condition this package exists to
end.

**You cannot return what never left.** The order has to be shipped,
delivered or partial. A draft or confirmed order has goods still on our
own shelf, and "returning" them is a cancellation, a different document
with different money attached.

**You cannot return more than was shipped.** The arithmetic is the mirror
image of hook_shipment_lines' over-ship gate and refuses in the same
shape, with all the numbers: shipped 3, already authorized 1, asked for
3, would make 4. A gate that only says "no" leaves somebody guessing
which of two returns is the wrong one. Quantities already authorized
count even though the goods may not be back yet -- an RMA is a claim on
those units, and issuing a second RMA for the same mug is how two refunds
get paid for one sale. An `expired` inbound shipment releases its claim
again, exactly as a `lost` outbound one releases its hold on the order.
The cap is read under a claim on the order (orders.action_claim,
object_claims): read without one, four overlapping authorizations all saw
the same three returnable and promised twelve back. And it is read
STRICTLY: an unreadable shipment history refuses with 503 rather than
reading as "nothing shipped", which refused with a 409 that told the
operator, wrongly, that the order shipped nothing.

**A known interaction, named rather than discovered later:**
hook_shipment_lines counts EVERY shipment line against the ordered
quantity regardless of direction, so an inbound line written through the
generic HTTP path would be refused as an over-ship. This action writes
its lines server-side, where hooks are bypassed by design, which is why
the RMA door is this object and not a form posting straight at
shipment_lines. The hook belongs to app-shipping and is not this slice's
to edit; the cost is that returns have exactly one entrance, which is
where the authorization argument wanted them anyway.
"""

import hmac
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import object_access
import object_claims
import object_collections
import object_ids
import object_records

ACTOR = "action_authorize_return"

# The goods reached the customer (or are on their way to them): there is
# something out there to send back. Deliberately the same three statuses
# system_order_fulfillment counts as shipped -- and note what is NOT here:
# a `lost` or `returned_to_sender` parcel never reached the customer, so
# its lines are not units anybody could be sending back.
SHIPPED_ONWARD = {"shipped", "in_transit", "delivered"}

# An inbound shipment in one of these has released its claim on the units:
# the offer lapsed and nothing ever came back, so the customer may be
# granted a fresh RMA for the same goods.
RELEASED_INBOUND_STATUSES = {"expired"}

# An order whose goods have left. Anything else is a cancellation, not a
# return.
RETURNABLE_ORDER_STATUSES = {"shipped", "delivered", "partial"}

REASONS = ("damaged", "wrong_item", "not_as_described", "no_longer_wanted",
           "arrived_late", "other")

DEFAULT_WINDOW_DAYS = 30


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _quantity(value):
    """Decimal, never a bare float -- quantities may be fractional, and
    binary-float arithmetic would turn an exact-fit return into an
    over-return."""
    try:
        return Decimal(_text(value) or "0")
    except InvalidOperation:
        return None


def _number(value):
    return format(value.normalize(), "f")


def _setting(base, key, default=""):
    """Duplicated on purpose, same as every other package that reads
    app_settings: there is no shared settings module in this codebase yet,
    and inventing one for a sixth copy is the layer this house rule
    (docs/logic-decisions.md #4) says to wait on."""
    try:
        # access: box configuration
        for row in object_records.read_collection_records("app_settings",
                                                          base_dir=base):
            if row.get("key") == key and _text(row.get("value")):
                return _text(row["value"])
    except Exception:
        pass
    return default


class HistoryUnreadable(Exception):
    """What shipped, or what is already promised back, cannot be read."""


def _history(base, collection, relevant, *, access):
    """Every row of `collection`; [] only when it is not installed (a fact),
    HistoryUnreadable for anything else (an unknown). Read as empty, an
    unreadable history said the order shipped nothing.

    What may still come back is a ceiling, so every row is read whatever
    require rule the caller is held to (a hidden inbound parcel would read
    as nothing promised back yet, and the same goods would be authorized
    twice); a ``relevant`` row hidden from the caller refuses the return
    (EvidenceFencedError) instead."""
    try:
        # access: gate evidence (unfenced; refuses if any row is fenced)
        rows = object_records.read_collection_records(collection, base_dir=base)
    except object_collections.CollectionNotFoundError:
        return []
    except object_access.MUST_ESCAPE:
        raise
    except Exception as exc:
        raise HistoryUnreadable(f"{collection}: {str(exc)[:160]}") from exc
    access.refuse_if_fenced(collection, [row for row in rows if relevant(row)])
    return rows


def _returnable_by_line(base, order_id, order_lines, *, access):
    """How much of each order line the customer may still send back.

    Shipped on a parcel that reached them, minus everything already
    claimed by an inbound shipment that has not expired. Both halves are
    folds over shipment_lines, because that is where the quantities are;
    nothing on the order itself is asked what it thinks.
    """
    shipments = _history(base, "shipments",
                         lambda row: _text(row.get("order_id")) == order_id, access=access)
    outbound = {row["id"] for row in shipments
                if _text(row.get("order_id")) == order_id
                and _text(row.get("direction")) != "inbound"
                and _text(row.get("status")) in SHIPPED_ONWARD}
    inbound = {row["id"] for row in shipments
               if _text(row.get("order_id")) == order_id
               and _text(row.get("direction")) == "inbound"
               and _text(row.get("status")) not in RELEASED_INBOUND_STATUSES}

    lines = _history(base, "shipment_lines",
                     lambda line: _text(line.get("shipment_id")) in outbound | inbound,
                     access=access)

    shipped = {}
    authorized = {}
    for line in lines:
        parent = _text(line.get("shipment_id"))
        key = _text(line.get("order_line_id"))
        amount = _quantity(line.get("quantity")) or Decimal(0)
        if parent in outbound:
            shipped[key] = shipped.get(key, Decimal(0)) + amount
        elif parent in inbound:
            authorized[key] = authorized.get(key, Decimal(0)) + amount

    returnable = {}
    for line in order_lines:
        returnable[line["id"]] = (shipped.get(line["id"], Decimal(0))
                                  - authorized.get(line["id"], Decimal(0)))
    return returnable, shipped, authorized


def _may_raise_a_return(base, request, order):
    """Who may raise an RMA against this order: whoever the permission
    engine lets UPDATE it through the orders API (its owner, an admin), or
    the bearer of the order's own portal_token -- the guest credential
    site_return_form accepts and forwards as `token`.

    Writes here are trusted server-side writes, so without this any
    signed-in user could raise a return on any order by id
    (bug-reports/2026-11-28-06-14-27). Checked before any other refusal,
    so the 409s below (with the order's lines and quantities in them) are
    only ever shown to somebody allowed to see them.

    Returns (allowed, as_guest). **The token is a guest's credential, and
    only a guest presents it.** It used to open the order for a signed-in
    caller too, so any account holding a buyer's tracking link -- forwarded,
    shoulder-surfed, pasted into a support chat -- got an RMA authorized,
    and the row named THEM in authorized_by, the field that says which
    human agreed to spend the shop's money (2026-11-30 simulation). A
    session is a claim about who someone is; a signed-in caller acts as
    that person, and that person must be one the orders API lets update
    the order (its owner, staff, an admin). The buyer who has an account
    and holds only the guest link opens it signed out. A guest is named
    by nobody: authorized_by stays blank on that path, which is what the
    schema says a blank means (a path that could not name an approver).
    """
    access = object_access.Access(request.get("_identity"), base_dir=base)
    if access.can("update", "orders", order):
        return True, False
    if access.signed_in:
        return False, False
    token = _text(request.get("token"))
    stored = _text(order.get("portal_token"))
    return bool(token and stored and hmac.compare_digest(stored, token)), True


def POST(request):
    base = _base_dir()
    order_id = _text(request.get("order_id"))
    if not order_id:
        return {"status": 400, "error": "order_id is required"}

    try:
        order = object_records.get_collection_record("orders", order_id,
                                                     base_dir=base)
    except Exception:
        return {"status": 404, "error": f"No such order: {order_id}"}
    allowed, as_guest = _may_raise_a_return(base, request, order)
    if not allowed:
        # The same answer as a missing order, so a guessed id learns nothing.
        return {"status": 404, "error": f"No such order: {order_id}"}
    request = dict(request, _as_guest=as_guest)

    # THE CLAIM, before what has shipped and what is already promised back
    # are read. The over-return cap below is read before anything is
    # written, so four overlapping authorizations of three mugs each, on an
    # order that shipped three, all passed it and promised twelve back.
    # Only the request holding orders.action_claim reads and writes; any
    # other is answered 409 in_progress with nothing written.
    try:
        claim, order = object_claims.take("orders", order_id, base_dir=base,
                                          actor=ACTOR)
    except object_claims.Busy:
        return object_claims.busy_answer("order", order_id)
    except object_records.RecordNotFoundError:
        return {"status": 404, "error": f"No such order: {order_id}"}
    except Exception as exc:
        return {"status": 503,
                "error": (f"This order cannot be claimed right now "
                          f"({str(exc)[:120]}), so no return was authorized. "
                          f"Try again in a moment.")}
    try:
        return _authorize(base, request, order, order_id)
    finally:
        object_claims.release("orders", order_id, claim, base_dir=base,
                              actor=ACTOR)


def _authorize(base, request, order, order_id):
    """Everything after the claim: read, decide, write."""
    access = object_access.Access(request.get("_identity"), base_dir=_base_dir())
    order_status = _text(order.get("status"))
    if order_status not in RETURNABLE_ORDER_STATUSES:
        return {"status": 409,
                "error": (f"This order is {order_status}, so nothing has left "
                          f"the building yet -- you cannot return what was "
                          f"never sent. Goods still on our own shelf come off "
                          f"an order by cancelling or amending it, which is a "
                          f"different document with different money attached.")}

    reason = _text(request.get("reason"))
    try:
        all_lines = _history(base, "order_lines",
                             lambda line: _text(line.get("order_id")) == order_id, access=access)
        order_lines = [line for line in all_lines
                       if _text(line.get("order_id")) == order_id]
        returnable, shipped, _claimed = _returnable_by_line(base, order_id,
                                                            order_lines, access=access)
    except HistoryUnreadable as exc:
        return {"status": 503,
                "error": (f"What this order shipped, or what is already "
                          f"promised back, cannot be read right now ({exc}), "
                          f"so how much may come back is unknown and no return "
                          f"was authorized. Try again in a moment.")}
    by_id = {line["id"]: line for line in order_lines}

    blockers = {"unknown_lines": [], "over_return": [], "bad_quantities": [],
                "missing_reason": ""}
    if not reason:
        blockers["missing_reason"] = (
            "A return has to say why. The reason decides what happens to the "
            "goods (damaged ones are disposed of as damage, not waste), "
            "whether the mistake was ours, and whether a restocking fee is "
            "fair -- and a reason asked for a week later is a guess.")
    elif reason not in REASONS:
        blockers["missing_reason"] = (
            f"Unknown reason {reason!r}; expected one of "
            f"{', '.join(REASONS)}.")

    requested = request.get("lines")
    wanted = []
    if not isinstance(requested, list) or not requested:
        blockers["bad_quantities"].append(
            {"order_line_id": "",
             "reason": "name at least one line to return; an RMA for "
                       "'something from that order' is not something anybody "
                       "can count a parcel against"})
    else:
        # A RUNNING cap: each accepted entry is taken off what may still
        # come back, so one order line named twice is checked against what
        # the first entry left, not against the original snapshot (two
        # entries of 3 against 3 shipped used to authorise 6).
        returnable = dict(returnable)
        for entry in requested:
            if not isinstance(entry, dict):
                blockers["bad_quantities"].append(
                    {"order_line_id": "", "reason": "line is not an object"})
                continue
            line_id = _text(entry.get("order_line_id"))
            if line_id not in by_id:
                blockers["unknown_lines"].append(line_id)
                continue
            quantity = _quantity(entry.get("quantity"))
            if quantity is None or quantity <= 0:
                blockers["bad_quantities"].append(
                    {"order_line_id": line_id,
                     "quantity": _text(entry.get("quantity")),
                     "reason": "a return line must return a positive quantity"})
                continue
            left = returnable.get(line_id, Decimal(0))
            if quantity > left:
                was_shipped = shipped.get(line_id, Decimal(0))
                blockers["over_return"].append({
                    "order_line_id": line_id,
                    "description": _text(by_id[line_id].get("description")),
                    "shipped": _number(was_shipped),
                    # Authorised before this request, plus what earlier
                    # entries of this same request already claimed.
                    "already_authorized": _number(was_shipped - left),
                    "asked_for": _number(quantity),
                    "would_make": _number(was_shipped - left + quantity),
                })
                continue
            returnable[line_id] = left - quantity
            wanted.append((by_id[line_id], quantity))

    if any(blockers.values()):
        return {"status": 409,
                "error": "Some of those lines cannot be returned.",
                **blockers}

    owner = (_text(order.get("owner_id"))
             or _text((request.get("_identity") or {}).get("user_id")))
    # Who agreed to spend the shop's money. A guest holding the order's link
    # is nobody's approval: blank, never the order's owner standing in for
    # one (_may_raise_a_return; `_as_guest` is set there, over whatever a
    # client sent).
    if request.get("_as_guest"):
        actor_user = ""
    else:
        actor_user = _text((request.get("_identity") or {}).get("user_id")) or owner

    today = _text(request.get("today")) or date.today().isoformat()
    try:
        window = int(_text(request.get("expires_days"))
                     or _setting(base, "returns.window_days")
                     or DEFAULT_WINDOW_DAYS)
    except ValueError:
        window = DEFAULT_WINDOW_DAYS
    if window < 0:
        window = DEFAULT_WINDOW_DAYS
    try:
        expires_on = (date.fromisoformat(today)
                      + timedelta(days=window)).isoformat()
    except ValueError:
        # A caller-supplied `today` that is not a date must not cost anybody
        # their RMA; the window is simply measured from the real one.
        expires_on = (date.today() + timedelta(days=window)).isoformat()

    shipment_id = object_ids.new_uuid4()
    rma_id = object_ids.new_uuid4()
    provenance = (f"Generated by {ACTOR} "
                  f"[orders/{order_id} return_authorizations/{rma_id}]")

    # access: the order's own history and the return raised against it, after the Access.can / portal token check above
    object_records.create_collection_record(
        "shipments",
        {
            "id": shipment_id,
            "order_id": order_id,
            "direction": "inbound",
            # Authorized, not open: the goods are still with the customer,
            # and `open` on an outbound shipment means a box we are filling.
            "status": "authorized",
            "service": "other",
            # Where it is coming FROM, stamped like every other address on
            # this collection: a return label printed next month must send
            # the parcel to where we were when we promised it.
            "ship_to_name": (_text(order.get("customer_name"))
                             or _text(order.get("customer_email"))),
            "notes": provenance,
            "owner_id": owner,
            "entity_id": _text(order.get("entity_id")),
        },
        base_dir=base, actor=ACTOR, row_check=access.row_check("create", "shipments"))

    created = []
    for order_line, quantity in wanted:
        line_id = object_ids.new_uuid4()
        # access: the order's own history and the return raised against it, after the Access.can / portal token check above
        object_records.create_collection_record(
            "shipment_lines",
            {
                "id": line_id,
                "shipment_id": shipment_id,
                "order_line_id": order_line["id"],
                "product_id": _text(order_line.get("product_id")),
                # Stamped from the order line, same as an outbound parcel: a
                # return sheet printed next year must still say what the
                # customer was told to put in the box.
                "description": _text(order_line.get("description")),
                "quantity": _number(quantity),
                "owner_id": owner,
            },
            base_dir=base, actor=ACTOR, row_check=access.row_check("create", "shipment_lines"))
        created.append({"id": line_id, "order_line_id": order_line["id"],
                        "description": _text(order_line.get("description")),
                        "quantity": _number(quantity)})

    # access: the order's own history and the return raised against it, after the Access.can / portal token check above
    object_records.create_collection_record(
        "return_authorizations",
        {
            "id": rma_id,
            "order_id": order_id,
            "shipment_id": shipment_id,
            # Stamped: the customer of this return is whoever bought the
            # goods, whatever the order record says next month.
            "customer_email": _text(order.get("customer_email")),
            "reason": reason,
            "reason_note": _text(request.get("reason_note")),
            "status": "authorized",
            "authorized_by": actor_user,
            "authorized_at": datetime.now(timezone.utc).isoformat(
                timespec="seconds"),
            "expires_on": expires_on,
            "owner_id": owner,
        },
        base_dir=base, actor=ACTOR, row_check=access.row_check("create", "return_authorizations"))

    return {"ok": True, "order_id": order_id, "return_id": rma_id,
            "shipment_id": shipment_id, "status_of_return": "authorized",
            "status_of_shipment": "authorized", "lines": len(created),
            "return_lines": created, "reason": reason,
            "expires_on": expires_on, "date": today,
            "note": "return authorized; nothing has moved and no money has "
                    "gone back -- the parcel arriving is one event and a human "
                    "deciding what is in it is another (action_disposition_"
                    "return)"}
