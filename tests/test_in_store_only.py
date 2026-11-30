"""A product can be sold in the shop only -- never basketed or reserved online.

"otherwise the inventory should have a flag to not allow pick reservations,
because sometimes you'd have a special only upon entry and they have a line
inside the store or outside, or even had people a number ticket so they
don't have line jumpers" -- Dan, 2026-11-30.

products.in_store_only refuses the online basket, checkout and any
reserving order line (the locked check), with one sentence
(object_reservations.online_refusal); products.show_online decides whether
the shop page still lists it; the counter (a back-office order) still sells
it. products.online_max_per_order caps what one online order may take.
Everything goes through the HTTP API (scripts/try_package.py's Sandbox).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def shop():
    with Sandbox(["app-shop", "app-pickup", "app-payments", "app-settings"]) as box:
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _product(box, "doughnut", on_hand=12, in_store_only="true", name="Doughnut special")
        _product(box, "mug", on_hand=5)
        yield box


def _put(box, collection, **row):
    row.setdefault("owner_id", "shop")
    return object_records.create_collection_record(collection, row, base_dir=box.data_dir)


def _product(box, product_id, *, on_hand, **fields):
    fields.setdefault("name", product_id.title())
    _put(box, "products", id=product_id, price_cents="300", product_type="physical",
         is_active="true", **fields)
    _put(box, "stock_moves", product_id=product_id, to_location_id="shelf",
         quantity=str(on_hand), reason="purchase", unit_cost_cents="100")


def _add(box, product_id, quantity="1", token=""):
    body = {"action": "add", "product_id": product_id, "quantity": quantity}
    if token:
        body["session_token"] = token
    return box.call("anon", "POST", "/objects/action_cart", body)


def test_an_in_store_only_product_cannot_go_in_an_online_basket(shop):
    status, body = _add(shop, "doughnut")
    assert status == 409, body
    assert body["code"] == "in_store_only"
    assert "sold in the shop only" in body["error"]
    assert "cannot be ordered or reserved online" in body["error"]
    assert not [i for i in object_records.read_collection_records(
        "cart_items", base_dir=shop.data_dir) if i["product_id"] == "doughnut"]


def test_a_basket_filled_before_the_flag_cannot_check_it_out(shop):
    """The flag set after somebody put it in a basket: checkout refuses it,
    with the same sentence, and nothing is ordered."""
    object_records.update_collection_record(
        "products", "doughnut", {"in_store_only": "false"}, base_dir=shop.data_dir)
    status, cart = _add(shop, "doughnut")
    assert status == 200
    object_records.update_collection_record(
        "products", "doughnut", {"in_store_only": "true"}, base_dir=shop.data_dir)
    status, body = shop.call("anon", "POST", "/objects/action_checkout",
                             {"session_token": cart["session_token"],
                              "customer_email": "b@example.test"})
    assert status == 409, body
    assert "sold in the shop only" in body["inactive"][0]["reason"]
    assert object_records.read_collection_records("orders", base_dir=shop.data_dir) == []


def test_no_reserving_order_line_can_hold_it_whoever_writes_it(shop):
    """The locked check: a line for it on an online order is refused for
    any writer, an admin over the API included."""
    status, cart = _add(shop, "mug")
    status, order = shop.call("anon", "POST", "/objects/action_checkout",
                              {"session_token": cart["session_token"],
                               "customer_email": "b@example.test"})
    assert status == 200, order
    status, body = shop.call("admin", "POST", "/collections/order_lines/records",
                             {"order_id": order["order_id"], "product_id": "doughnut",
                              "description": "Doughnut", "quantity": "1",
                              "unit_price_cents": "300", "owner_id": "shop"})
    assert status == 409, body
    assert body["check"] == "stock_hold" and "sold in the shop only" in body["error"]


def test_the_counter_still_sells_it(shop):
    """A back-office order does not reserve, so the flag does not touch it."""
    status, order = shop.call("admin", "POST", "/collections/orders/records",
                              {"doc_type": "sale", "number": "TILL-1",
                               "customer_name": "Walk-in", "owner_id": "shop"})
    assert status == 201, order
    status, line = shop.call("admin", "POST", "/collections/order_lines/records",
                             {"order_id": order["record"]["id"], "product_id": "doughnut",
                              "description": "Doughnut", "quantity": "2",
                              "unit_price_cents": "300", "owner_id": "shop"})
    assert status == 201, line


def test_the_shop_page_shows_it_as_in_store_only_unless_told_not_to(shop):
    status, page = shop.call("anon", "GET", "/objects/site_shop")
    assert status == 200
    assert "Doughnut special" in page and "In store only" in page
    status, detail = shop.call("anon", "GET", "/objects/site_shop?product_id=doughnut")
    assert status == 200 and "In store only" in detail
    assert 'value="doughnut"' not in detail          # no Add form for it

    object_records.update_collection_record(
        "products", "doughnut", {"show_online": "false"}, base_dir=shop.data_dir)
    status, page = shop.call("anon", "GET", "/objects/site_shop")
    assert "Doughnut special" not in page
    status, _ = shop.call("anon", "GET", "/objects/site_shop?product_id=doughnut")
    assert status == 404


def test_show_online_off_does_not_hide_a_product_that_sells_online(shop):
    object_records.update_collection_record(
        "products", "mug", {"show_online": "false"}, base_dir=shop.data_dir)
    status, page = shop.call("anon", "GET", "/objects/site_shop")
    assert "Mug" in page


def test_an_online_order_takes_at_most_the_per_order_limit(shop):
    object_records.update_collection_record(
        "products", "mug", {"online_max_per_order": "2"}, base_dir=shop.data_dir)
    status, cart = _add(shop, "mug", "2")
    assert status == 200
    status, body = _add(shop, "mug", "1", token=cart["session_token"])
    assert status == 409 and body["code"] == "online_limit"
    assert "limited to 2 per online order" in body["error"]
    # A second line of the same product counts toward the same limit.
    status, body = shop.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "mug", "quantity": "1",
                              "line_note": "gift wrap",
                              "session_token": cart["session_token"]})
    assert status == 409
    status, order = shop.call("anon", "POST", "/objects/action_checkout",
                              {"session_token": cart["session_token"],
                               "customer_email": "b@example.test"})
    assert status == 200, order


def test_the_flags_are_declared_on_products():
    schema = json.loads((ROOT / "packages/app-catalog/schemas/products.json").read_text())
    fields = {f["name"]: f for f in schema["fields"]}
    assert fields["in_store_only"]["default"] == "false"
    assert fields["show_online"]["default"] == "true"
    assert fields["online_max_per_order"]["type"] == "integer"
