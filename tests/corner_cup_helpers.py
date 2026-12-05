"""Shared helpers for the test_corner_cup_*.py files (the counter café simulation).

The fixtures here are imported by name into each test file."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import pytest

import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]

PACKAGES = ["app-shop", "app-pickup", "app-payments", "app-settings",
            "app-disputes", "app-kitchen", "app-counter", "app-promotions"]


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


@contextmanager
def _cafe_box(enforce=True):
    with Sandbox(PACKAGES, enforce=enforce) as box:
        box.add_user("cara", roles=["cashier"])
        box.add_user("lee", roles=["shift_lead"])
        box.add_user("mo", roles=["manager"])
        box.add_user("own", roles=["owner"])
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


@pytest.fixture()
def cafe():
    with _cafe_box() as box:
        yield box


def _pay(box, invoice_id, amount=None, user="mo"):
    invoice = _get(box, "invoices", invoice_id)
    status, body = box.call(user, "POST", "/collections/payments/records",
                            {"invoice_id": invoice_id,
                             "amount_cents": amount or invoice["total_cents"],
                             "method": "cash", "received_on": "2026-11-30"})
    assert status == 201, body
    return body


def _void(box, line_id, reason="customer_error", user="cara", **extra):
    return box.call(user, "POST", "/objects/action_counter_void",
                    {"order_line_id": line_id, "reason_code": reason, **extra})


def _line_of(box, sale, product_id):
    return next(row for row in _lines(box, "order_lines", "order_id", sale["order_id"])
                if row["product_id"] == product_id)


def _correct(box, line_id, user="cara", **payload):
    payload.setdefault("quantity", "1")
    payload.setdefault("reason_code", "wrong_item_by_staff")
    return box.call(user, "POST", "/objects/action_counter_correct",
                    {"order_line_id": line_id, **payload})


def _paid_sale(box, *items, **sell):
    sale = _sell(box, *items, **sell)
    status, body = box.call("cara", "POST", "/objects/action_counter_pay",
                            {"order_id": sale["order_id"], "method": "cash"})
    assert status == 200, body
    return sale


def _on_hand(box, product_id):
    import object_stock
    return object_stock.total_quantity(product_id, base_dir=box.data_dir)


def _goodwill(box, user="lee", **row):
    row.setdefault("form", "free_item")
    row.setdefault("value_cents", "300")
    row.setdefault("reason_code", "goodwill")
    status, body = box.call(user, "POST", "/collections/goodwill/records", row)
    return status, (body.get("record", body) if isinstance(body, dict) else body)


def _run(object_id, **payload):
    import object_execution
    import python_object_runtime
    outcome = object_execution.execute_object(
        python_object_runtime.PythonObjectRuntime(),
        object_execution.ObjectExecutionRequest(object_id, method="EVENT", payload=payload))
    assert outcome.ok, outcome
    return outcome.result


@pytest.fixture()
def books_cafe(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    with Sandbox(PACKAGES + ["app-finance"]) as box:
        box.add_user("mo", roles=["manager"])
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _put(box, "products", id="soup", name="Soup", price_cents="650",
             product_type="physical", is_active="true")
        _put(box, "stock_moves", product_id="soup", to_location_id="shelf",
             quantity="20", reason="purchase", unit_cost_cents="200")
        yield box


def _waste(box, user="cara", **payload):
    payload.setdefault("reason_code", "quality")
    return box.call(user, "POST", "/objects/action_counter_waste", payload)
