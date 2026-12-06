"""action_open_dispute -- staff record a customer's claim about a shop sale.

POST {kind, summary, detail?, order_id?, shipment_id?, payment_id?,
      customer_email?}

Why an action and not the record API. disputes.order_id, shipment_id and
payment_id declare `relation.requires: update`, so over the API a row may
point only at an order its writer may change: a customer's dispute cannot
name somebody else's order or payment. That is right for customers and
wrong for the counter, where the person taking the call is a cashier who
may READ every sale and change none, and the sale is the shop's -- so the
API answered a cashier's dispute about a shop order with 403. Giving staff
update on orders would let them reprice and void bills; loosening the
relation would let a customer point a dispute at anybody's order. Neither.
This action is the grant (docs/package-authoring.md, "An action that is
the grant"), and checks for itself what the relation check stood for:

- **Role.** Staff only (object_corrections.staff_refusal, from the execute
  rules this package ships for cashier, shift_lead, manager and owner),
  whatever the server's enforcement setting.
- **Scope.** The order and the payment are read AS THE CALLER (staff roles
  read every sale; a customer would see only their own, but customers do
  not get this far). A payment named beside an order must be a payment on
  that order's bill, owned by the order's account. A shipment, which staff
  roles do not read, is read under this action's authority only when it
  is the named order's own shipment, and a deny rule naming the caller
  still wins; without an order, the caller has to be able to read it. A
  refused record answers exactly like a missing one, without the id.
- **State.** The row is opened `open`, owned by and opened_by the caller,
  with no resolution: closing it, and paying anything out, is
  action_resolve_dispute's door and its own checks.

Nothing about orders, payments or shipments is written here.
"""

import os

import object_access
import object_collections
import object_corrections
import object_ids
import object_records

ACTOR = "action_open_dispute"
KINDS = ("shipment", "delivery", "payment", "product", "other")


def _base_dir():
    return os.environ.get("DBBASIC_DATA_DIR", "data")


def _text(value):
    return str(value if value is not None else "").strip()


def _missing(what):
    return {"status": 404, "error": f"No such {what}."}


def _mismatch(what):
    return {"status": 409, "code": "order_mismatch",
            "error": f"{what}; nothing was recorded."}


def _on_the_orders_bill(order, payment):
    invoice_id = _text(order.get("invoice_id"))
    return (bool(invoice_id)
            and _text(payment.get("invoice_id")) == invoice_id
            and _text(payment.get("owner_id")) == _text(order.get("owner_id")))


def _shipment(base, access, shipment_id, order):
    """(row, refusal). Staff roles do not read shipments, so a shipment is
    taken under this action's authority only as the named order's own."""
    if not order:
        row = access.get("shipments", shipment_id)
        return (row, None) if row is not None else (None, _missing("shipment"))
    try:
        # access: role-only object (execute granted to staff roles); a shipment is taken only as the order the caller read through access.get, and denied_by_rule below still refuses
        row = object_records.get_collection_record("shipments", shipment_id, base_dir=base)
    except (object_records.RecordNotFoundError, object_records.InvalidRecordIdError,
            object_collections.CollectionNotFoundError):
        row = None
    if row is None or object_corrections.denied_by_rule(access, "read", "shipments", row):
        return None, _missing("shipment")
    if _text(row.get("order_id")) != _text(order.get("id")):
        return None, _mismatch("That shipment is not a shipment of this order")
    return row, None


def POST(request):
    base = _base_dir()
    access = object_access.Access(request.get("_identity"), base_dir=base)
    staff = object_corrections.staff_refusal(access, "action_open_dispute",
                                             doing="open a dispute here")
    if staff:
        return staff

    kind = _text(request.get("kind"))
    if kind not in KINDS:
        return {"status": 400,
                "error": f"kind is one of {', '.join(KINDS)}."}
    summary = _text(request.get("summary"))
    if not summary or len(summary) > 300:
        return {"status": 400,
                "error": "summary is required: one line, at most 300 characters."}
    email = _text(request.get("customer_email"))
    if len(email) > 254:
        return {"status": 400, "error": "customer_email is at most 254 characters."}

    order_id = _text(request.get("order_id"))
    payment_id = _text(request.get("payment_id"))
    shipment_id = _text(request.get("shipment_id"))

    order = {}
    if order_id:
        order = access.get("orders", order_id)
        if order is None:
            return _missing("order")
    if payment_id:
        payment = access.get("payments", payment_id)
        if payment is None:
            return _missing("payment")
        if order and not _on_the_orders_bill(order, payment):
            return _mismatch("That payment is not a payment on this order")
    if shipment_id:
        _, refusal = _shipment(base, access, shipment_id, order)
        if refusal:
            return refusal

    dispute_id = object_ids.new_uuid4()
    who = access.user_id
    # access: role-only object (execute granted to staff roles); the new row is the caller's own and points only at records checked above
    object_records.create_collection_record(
        "disputes",
        {"id": dispute_id, "kind": kind, "order_id": order_id,
         "shipment_id": shipment_id, "payment_id": payment_id,
         "opened_by": who, "customer_email": email, "summary": summary,
         "detail": _text(request.get("detail")), "status": "open",
         "owner_id": who},
        base_dir=base, actor=f"{ACTOR}:{who}", row_check=access.row_check("create", "disputes"))
    return {"ok": True, "dispute_id": dispute_id, "status": "open"}
