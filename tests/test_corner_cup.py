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
            "app-disputes", "app-kitchen", "app-counter"]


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


# --- 2. a sold line is not rewritten in place -----------------------------------------


def _sale_lines(box, sale):
    order_line = _lines(box, "order_lines", "order_id", sale["order_id"])[0]
    invoice_line = _lines(box, "invoice_lines", "invoice_id", sale["invoice_id"])[0]
    return order_line, invoice_line


def test_checkout_links_each_invoice_line_to_the_order_line_it_bills(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "2"))
    order_lines = {row["id"]: row for row in _lines(cafe, "order_lines", "order_id", sale["order_id"])}
    invoice_lines = _lines(cafe, "invoice_lines", "invoice_id", sale["invoice_id"])
    assert sorted(row["order_line_id"] for row in invoice_lines) == sorted(order_lines)


def test_a_paid_order_line_cannot_be_edited_into_another_item(cafe):
    """Corner Cup turned a paid soup into a salad by editing the order line
    and, separately, the invoice line; the invoice read paid with 150 due.
    The shop's own login, a manager and an admin are all refused."""
    cafe.add_user("shop", roles=["manager"])
    sale = _sell(cafe, ("soup", "1"))
    _pay(cafe, sale["invoice_id"])
    order_line, invoice_line = _sale_lines(cafe, sale)
    for user in ("shop", "mo", "admin"):
        status, body = cafe.call(user, "PUT", f"/collections/order_lines/records/{order_line['id']}",
                                 {"description": "Salad", "product_id": "salad",
                                  "unit_price_cents": "500"})
        assert status in ((403, 409) if user == "mo" else (409,)), (user, body)
        if status == 409:
            assert body["code"] == "check_refused" and "paid" in body["error"]
        status, body = cafe.call(user, "PUT", f"/collections/invoice_lines/records/{invoice_line['id']}",
                                 {"description": "Salad", "unit_price_cents": "500"})
        assert status in (403, 409), (user, body)
    status, body = cafe.call("admin", "PUT", f"/collections/invoice_lines/records/{invoice_line['id']}",
                             {"description": "Salad", "unit_price_cents": "500"})
    assert status == 409, body
    for collection, row in (("order_lines", order_line), ("invoice_lines", invoice_line)):
        status, body = cafe.call("admin", "DELETE", f"/collections/{collection}/records/{row['id']}")
        assert status == 409, (collection, body)
    invoice = _get(cafe, "invoices", sale["invoice_id"])
    assert invoice["total_cents"] == "650" and invoice["balance_due_cents"] == "0"
    assert _get(cafe, "order_lines", order_line["id"])["description"] == "Soup"


def test_a_paid_order_takes_no_new_priced_line_but_a_kitchen_note_still_changes(cafe):
    sale = _sell(cafe, ("soup", "1"))
    _pay(cafe, sale["invoice_id"])
    order_line, _ = _sale_lines(cafe, sale)
    with pytest.raises(object_records.CheckRefusedError):
        _put(cafe, "order_lines", order_id=sale["order_id"], description="Cookie",
             quantity="1", unit_price_cents="250")
    with pytest.raises(object_records.CheckRefusedError):
        _put(cafe, "invoice_lines", invoice_id=sale["invoice_id"], description="Cookie",
             quantity="1", unit_price_cents="250")
    # A zero-priced line (a remake's ticket line) changes nobody's money.
    _put(cafe, "order_lines", order_id=sale["order_id"], description="Soup (remake)",
         quantity="1", unit_price_cents="0")
    object_records.update_collection_record(
        "order_lines", order_line["id"], {"line_note": "no croutons"}, base_dir=cafe.data_dir)


def test_a_paid_line_keeps_its_unit_but_a_partner_reference_still_changes(cafe):
    """unit_code (app-exchange's units on lines) says what the quantity
    counts: ten kilograms and ten bags are different sales, so once money
    has arrived it freezes with the quantity. A partner's id for the line is
    a reference, not a term of the sale, and stays writable."""
    sale = _sell(cafe, ("soup", "1"))
    _pay(cafe, sale["invoice_id"])
    order_line, invoice_line = _sale_lines(cafe, sale)
    for collection, row in (("order_lines", order_line), ("invoice_lines", invoice_line)):
        with pytest.raises(object_records.CheckRefusedError):
            object_records.update_collection_record(collection, row["id"], {"unit_code": "KGM"},
                                                    base_dir=cafe.data_dir)
    object_records.update_collection_record("order_lines", order_line["id"],
                                            {"partner_line_id": "their-7"},
                                            base_dir=cafe.data_dir)


def test_an_invoiced_unpaid_line_is_not_deleted_out_from_under_its_invoice(cafe):
    """Deleting a line of an unpaid order left the invoice billing it."""
    cafe.add_user("shop", roles=["manager"])
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    order_line, _ = _sale_lines(cafe, sale)
    status, body = cafe.call("shop", "DELETE", f"/collections/order_lines/records/{order_line['id']}")
    assert status == 409, body
    assert "void" in body["error"]
    status, body = cafe.call("shop", "PUT", f"/collections/order_lines/records/{order_line['id']}",
                             {"quantity": "3"})
    assert status == 409, body
    assert len(_lines(cafe, "order_lines", "order_id", sale["order_id"])) == 2


def test_an_order_nobody_has_invoiced_is_still_edited_freely(cafe):
    order = _put(cafe, "orders", number="PO-1", customer_name="Mill", doc_type="purchase")
    line = _put(cafe, "order_lines", order_id=order["id"], description="Flour",
                quantity="1", unit_price_cents="900")
    object_records.update_collection_record("order_lines", line["id"], {"quantity": "2"},
                                            base_dir=cafe.data_dir)
    object_records.delete_collection_record("order_lines", line["id"], base_dir=cafe.data_dir)


def test_the_line_freeze_checks_are_declared_on_both_line_schemas():
    """A check object no schema names never runs (AGENTS.md: wired by the
    schema, not by its name)."""
    import json
    for path, obj in (("packages/app-orders/schemas/order_lines.json", "system_line_freeze"),
                      ("packages/app-invoices/schemas/invoice_lines.json",
                       "system_invoice_line_freeze")):
        schema = json.loads((ROOT / path).read_text())
        checks = {c["object"]: c for c in schema["locked_checks"]}
        assert checks[obj]["lock"] == "ledger"
        assert checks[obj]["on"]["delete"] is True


# --- 3. a void takes an item off the order and its invoice together ------------------


def _void(box, line_id, reason="customer_error", user="cara", **extra):
    return box.call(user, "POST", "/objects/action_counter_void",
                    {"order_line_id": line_id, "reason_code": reason, **extra})


def _line_of(box, sale, product_id):
    return next(row for row in _lines(box, "order_lines", "order_id", sale["order_id"])
                if row["product_id"] == product_id)


def test_a_cashier_voids_an_unpaid_item_from_the_order_and_its_invoice_together(cafe):
    """Corner Cup deleted the tea from an unpaid order and the invoice kept
    billing it. A void zeroes both lines, records why and who, and restates
    both totals by exactly that line."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    status, body = _void(cafe, tea["id"], note="changed their mind")
    assert status == 200, body
    order_line = _get(cafe, "order_lines", tea["id"])
    invoice_line = next(row for row in _lines(cafe, "invoice_lines", "invoice_id", sale["invoice_id"])
                        if row["order_line_id"] == tea["id"])
    for row in (order_line, invoice_line):
        assert row["quantity"] == "0" and row["line_total_cents"] == "0"
        assert row["void_reason_code"] == "customer_error"
        assert row["voided_by"] == "cara" and row["voided_at"]
    order = _get(cafe, "orders", sale["order_id"])
    invoice = _get(cafe, "invoices", sale["invoice_id"])
    assert order["total_cents"] == invoice["total_cents"] == "650"
    assert invoice["balance_due_cents"] == "650"
    # Both rows are still there: the history shows what was rung up.
    assert len(_lines(cafe, "order_lines", "order_id", sale["order_id"])) == 2
    status, body = _void(cafe, tea["id"])
    assert status == 409 and "already voided" in body["error"]


def test_a_void_needs_a_reason_code_the_shop_lists(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    for reason in ("", "because", "goodwill"):     # goodwill is not a void reason
        status, body = _void(cafe, tea["id"], reason=reason)
        assert status == 422, (reason, body)
        assert "customer_error" in body["error"]
    # Codes are data: a manager adds one and it can be cited.
    status, body = cafe.call("mo", "POST", "/collections/correction_reasons/records",
                             {"code": "spilled", "label": "Spilled at the counter",
                              "applies_to": "void,waste"})
    assert status == 201, body
    status, body = _void(cafe, tea["id"], reason="spilled")
    assert status == 200, body
    status, body = cafe.call("cara", "POST", "/collections/correction_reasons/records",
                             {"code": "whim", "label": "Whim", "applies_to": "void"})
    assert status == 403, body


def test_a_paid_item_is_not_voided(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    _pay(cafe, sale["invoice_id"])
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 409 and "action_counter_correct" in body["error"]


def test_the_void_fields_cannot_be_typed_over_the_api(cafe):
    """read_only: a PUT cannot fake a void (and skip the invoice)."""
    cafe.add_user("shop", roles=["manager"])
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    status, body = cafe.call("shop", "PUT", f"/collections/order_lines/records/{tea['id']}",
                             {"quantity": "0", "line_total_cents": "0",
                              "voided_at": "2026-11-30T10:00:00Z",
                              "void_reason_code": "customer_error"})
    assert status in (400, 403, 409), body
    assert _get(cafe, "order_lines", tea["id"])["quantity"] == "1"


def test_a_void_refuses_where_the_tax_was_worked_out_over_the_whole_bill(cafe):
    """Restating document-level tax for one line is the owner's open
    tax-basis decision: the void refuses and changes nothing."""
    _setting(cafe, "shop.tax_rate_bps", "1000")
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    before = _get(cafe, "invoices", sale["invoice_id"])
    status, body = _void(cafe, tea["id"])
    assert status == 409 and "tax" in body["error"], body
    assert _get(cafe, "invoices", sale["invoice_id"]) == before
    assert _get(cafe, "order_lines", tea["id"])["quantity"] == "1"


def test_a_customer_cannot_void(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"], user="cust")
    assert status == 403, body
