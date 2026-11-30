"""The storefront says what can still be PROMISED, not what is on the shelf.

Once online orders hold their goods from checkout (tests/test_online_
reservations.py), "In stock" read from on hand alone invites a shopper to a
checkout that will refuse them: three mugs on the shelf, three unpaid
orders holding them. The product page, the variant picker and the basket
now say "Only N left" / "Sold out" from AVAILABLE (on hand less what live
online orders hold), and say nothing else about those orders -- a number
only when it is small (shop.low_stock_threshold, default 3), never who
holds what. Through the HTTP API (scripts/try_package.py's Sandbox).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import object_records
import object_reservations
from scripts.try_package import Sandbox


@pytest.fixture()
def shop():
    with Sandbox(["app-shop", "app-payments", "app-settings"]) as box:
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _product(box, "mug", on_hand=3)
        yield box


def _put(box, collection, **row):
    row.setdefault("owner_id", "shop")
    return object_records.create_collection_record(collection, row, base_dir=box.data_dir)


def _product(box, product_id, *, on_hand, **fields):
    fields.setdefault("name", product_id.title())
    _put(box, "products", id=product_id, price_cents="1000", product_type="physical",
         is_active="true", **fields)
    if on_hand:
        _put(box, "stock_moves", product_id=product_id, to_location_id="shelf",
             quantity=str(on_hand), reason="purchase", unit_cost_cents="400")


def _buy(box, product_id="mug", quantity="1", email="holder@example.test"):
    status, cart = box.call("anon", "POST", "/objects/action_cart",
                            {"action": "add", "product_id": product_id,
                             "quantity": quantity})
    status, body = box.call("anon", "POST", "/objects/action_checkout",
                            {"session_token": cart["session_token"],
                             "customer_email": email})
    assert status == 200, body
    return body


def _stock_line(html):
    """The one availability line the product page draws."""
    import re
    found = re.search(r'<p class="stock">([^<]*)</p>', html)
    return found.group(1) if found else ""


def _page(box, product_id="mug"):
    status, html = box.call("anon", "GET", f"/objects/site_shop?product_id={product_id}")
    assert status == 200
    return html


def test_the_product_page_counts_what_other_orders_hold(shop):
    """Three on the shelf. On hand alone said "In stock" all the way to the
    third unpaid order -- and checkout then refused the fourth shopper."""
    assert "Only 3 left" in _page(shop)
    _buy(shop)
    assert "Only 2 left" in _page(shop)
    _buy(shop, quantity="2")
    assert _stock_line(_page(shop)) == "Sold out"


def test_plenty_says_in_stock_and_no_number(shop):
    _product(shop, "lamp", on_hand=40)
    _buy(shop, "lamp", quantity="5")
    assert _stock_line(_page(shop, "lamp")) == "In stock"


def test_the_page_says_nothing_about_whose_orders_hold_it(shop):
    body = _buy(shop, email="private.person@example.test")
    page = _page(shop)
    assert "private.person" not in page
    assert body["order_id"][:8].upper() not in page
    assert body["order_id"] not in page


def test_the_threshold_is_a_setting(shop):
    status, _ = shop.call("admin", "POST", "/collections/app_settings/records",
                          {"key": "shop.low_stock_threshold", "value": "0"})
    assert status == 201
    assert _stock_line(_page(shop)) == "In stock"


def test_the_basket_says_only_n_left_and_sold_out(shop):
    status, cart = shop.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "mug"})
    line = cart["lines"][0]
    assert line["stock"] == {"state": "low", "left": 3}
    _buy(shop, quantity="3")
    status, cart = shop.call("anon", "POST", "/objects/action_cart",
                             {"action": "get", "session_token": cart["session_token"]})
    assert cart["lines"][0]["stock"] == {"state": "sold_out", "left": 0}

    status, html = shop.call("anon", "POST", "/objects/site_shop",
                             {"do": "set", "product_id": "mug", "quantity": "1",
                              "cart_item_id": line["cart_item_id"],
                              "session_token": cart["session_token"]})
    assert "Sold out" in html


def test_a_variant_held_by_other_orders_is_shown_sold_out(shop):
    _put(shop, "products", id="tote", name="Tote", price_cents="0",
         product_type="physical", is_active="true")
    _product(shop, "tote-m", on_hand=1, parent_product_id="tote",
             options='{"size": "M"}', name="Tote M")
    _product(shop, "tote-l", on_hand=2, parent_product_id="tote",
             options='{"size": "L"}', name="Tote L")
    _buy(shop, "tote-m")
    page = _page(shop, "tote")
    assert 'value="tote-m" disabled' in page and "Sold out" in page
    assert 'value="tote-l" required' in page and "Only 2 left" in page


def test_what_may_be_promised_is_pure_and_shows_a_number_only_when_small():
    promise = object_reservations.promise
    assert promise(Decimal("0")) == {"state": "sold_out", "left": 0}
    assert promise(Decimal("-2")) == {"state": "sold_out", "left": 0}
    assert promise(Decimal("2")) == {"state": "low", "left": 2}
    assert promise(Decimal("4")) == {"state": "in_stock", "left": None}
    assert promise(Decimal("4"), low=0) == {"state": "in_stock", "left": None}
    assert promise(Decimal("1.5"), low=3) == {"state": "low", "left": Decimal("1.5")}
