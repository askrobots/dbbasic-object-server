"""The counter café: what a Haiku simulation of "Corner Cup" found.

A simulated café ran a day of counter and pickup sales through the HTTP API
and kept getting the same answer from different directions: a sale that has
been paid for could still be rewritten in place, two documents about the
same sale drifted apart, and the staff could not see the shop's own orders
so they all signed in as the owner. Each test here was written against the
bug first (it failed), through the HTTP API in process
(scripts/try_package.py's Sandbox, permission enforcement on), the way a
cashier, a manager and a customer reach the box.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]

PACKAGES = ["app-shop", "app-pickup", "app-payments", "app-settings",
            "app-disputes", "app-kitchen"]


def _put(box, collection, **row):
    row.setdefault("owner_id", "shop")
    return object_records.create_collection_record(collection, row, base_dir=box.data_dir)


def _rows(box, collection):
    return object_records.read_collection_records(collection, base_dir=box.data_dir)


def _get(box, collection, record_id):
    return object_records.get_collection_record(collection, record_id, base_dir=box.data_dir)


def _setting(box, key, value):
    status, body = box.call("admin", "POST", "/collections/app_settings/records",
                            {"key": key, "value": value})
    assert status == 201, body


def _sell(box, *items, method="counter", email="guest@example.test"):
    """A guest counter sale through the public basket and checkout.
    items: (product_id, quantity) pairs. Returns the checkout answer."""
    status, cart = box.call("anon", "POST", "/objects/action_cart",
                            {"action": "add", "product_id": items[0][0],
                             "quantity": items[0][1]})
    assert status == 200, cart
    for product_id, quantity in items[1:]:
        status, cart = box.call("anon", "POST", "/objects/action_cart",
                                {"action": "add", "product_id": product_id,
                                 "quantity": quantity,
                                 "session_token": cart["session_token"]})
        assert status == 200, cart
    status, out = box.call("anon", "POST", "/objects/action_checkout",
                           {"session_token": cart["session_token"],
                            "customer_email": email, "fulfillment_method": method})
    assert status == 200, out
    return out


def _lines(box, collection, parent_field, parent_id):
    return [row for row in _rows(box, collection) if row.get(parent_field) == parent_id]


@pytest.fixture()
def cafe():
    with Sandbox(PACKAGES) as box:
        box.add_user("cara", roles=["cashier"])
        box.add_user("lee", roles=["shift_lead"])
        box.add_user("mo", roles=["manager"])
        box.add_user("cust")
        _setting(box, "shop.auto_fulfill", "false")
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _put(box, "locations", id="cust", name="Customers", location_type="customer")
        _put(box, "products", id="soup", name="Soup", price_cents="650",
             product_type="physical", is_active="true")
        _put(box, "products", id="salad", name="Salad", price_cents="500",
             product_type="physical", is_active="true")
        _put(box, "products", id="tea", name="Tea", price_cents="300",
             product_type="physical", is_active="true")
        for product_id in ("soup", "salad", "tea"):
            _put(box, "stock_moves", product_id=product_id, to_location_id="shelf",
                 quantity="20", reason="purchase", unit_cost_cents="200")
        yield box


def _pay(box, invoice_id, amount=None, user="mo"):
    invoice = _get(box, "invoices", invoice_id)
    status, body = box.call(user, "POST", "/collections/payments/records",
                            {"invoice_id": invoice_id,
                             "amount_cents": amount or invoice["total_cents"],
                             "method": "cash", "received_on": "2026-11-30"})
    assert status == 201, body
    return body


# --- 1. staff see the shop's sales -------------------------------------------------


@pytest.mark.parametrize("user", ["cara", "lee", "mo"])
def test_staff_read_the_shops_orders_invoices_payments_refunds_and_disputes(cafe, user):
    """Checkout files a guest sale under the shop's account, and every grant
    was owner-scoped, so a cashier or manager listing orders saw none: the
    simulated staff signed in as the owner, and every act was attributed to
    one login."""
    sale = _sell(cafe, ("soup", "1"))
    payment = _pay(cafe, sale["invoice_id"])
    _put(cafe, "disputes", kind="product", order_id=sale["order_id"],
         summary="Soup was cold")
    for collection, wanted in (("orders", sale["order_id"]),
                               ("invoices", sale["invoice_id"]),
                               ("payments", payment["record"]["id"]
                                if "record" in payment else payment["id"])):
        status, body = cafe.call(user, "GET", f"/collections/{collection}/records")
        assert status == 200, body
        assert wanted in {row["id"] for row in body["records"]}, (collection, body)
    for collection in ("order_lines", "invoice_lines", "refunds", "disputes"):
        status, body = cafe.call(user, "GET", f"/collections/{collection}/records")
        assert status == 200, (collection, body)
    status, body = cafe.call(user, "GET", "/collections/disputes/records")
    assert [row["summary"] for row in body["records"]] == ["Soup was cold"]


def test_a_customer_still_sees_only_their_own_orders(cafe):
    """The staff grant is by role: a signed-in customer with no role reads
    nothing of the guest's sale."""
    _sell(cafe, ("soup", "1"))
    for collection in ("orders", "invoices", "payments", "disputes"):
        status, body = cafe.call("cust", "GET", f"/collections/{collection}/records")
        assert status == 200, body
        assert body["records"] == [], collection
