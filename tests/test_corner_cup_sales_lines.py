"""The counter café (staff reads, frozen sale lines and voids); see tests/corner_cup_helpers.py.

Split from the former tests/test_corner_cup.py: the Haiku "Corner Cup" simulation,
through the HTTP API in process, permission enforcement on."""

from __future__ import annotations

import json

import pytest

import object_records

from corner_cup_helpers import (  # noqa: F401
    ROOT,
    cafe,
    _get,
    _line_of,
    _lines,
    _pay,
    _put,
    _sell,
    _setting,
    _void,
)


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


def test_a_cashier_voids_an_unpaid_item_from_the_order_and_its_invoice_together(cafe):
    """Corner Cup deleted the tea from an unpaid order and the invoice kept
    billing it. A void zeroes the order line, records why and who, and
    restates the order by exactly that line. The issued invoice keeps its
    total (decision 1, 2026-11-30: an issued invoice's total never
    changes): a credit note citing the tea is issued and applied, so the
    invoice owes exactly what the order now says."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    status, body = _void(cafe, tea["id"], note="changed their mind")
    assert status == 200, body
    order_line = _get(cafe, "order_lines", tea["id"])
    assert order_line["quantity"] == "0" and order_line["line_total_cents"] == "0"
    assert order_line["void_reason_code"] == "customer_error"
    assert order_line["voided_by"] == "cara" and order_line["voided_at"]
    invoice_line = next(row for row in _lines(cafe, "invoice_lines", "invoice_id", sale["invoice_id"])
                        if row["order_line_id"] == tea["id"])
    assert invoice_line["quantity"] == "1" and invoice_line["line_total_cents"] == "300"
    [note_id] = body["credit_note_ids"]
    note = _get(cafe, "invoices", note_id)
    assert (note["doc_type"], note["credits_invoice_id"], note["total_cents"],
            note["reason_code"]) == ("credit_note", sale["invoice_id"], "300", "customer_error")
    [credit_line] = _lines(cafe, "invoice_lines", "invoice_id", note_id)
    assert credit_line["credits_line_id"] == invoice_line["id"]
    order = _get(cafe, "orders", sale["order_id"])
    invoice = _get(cafe, "invoices", sale["invoice_id"])
    assert order["total_cents"] == "650" and invoice["total_cents"] == "950"
    assert invoice["balance_due_cents"] == "650" and invoice["status"] == "sent"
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


def test_a_void_takes_off_exactly_the_tax_the_line_was_stamped_with(cafe):
    """The void used to refuse where the tax was worked out over the whole
    bill: how much of it was the tea's was not recorded. Decision 2
    (2026-11-30): checkout stamps the rate and each line's share on the
    invoice line, so the void takes off exactly that -- 950 at 10% is 95,
    the soup carrying 65 and the tea 30 -- from the order, and the credit
    note gives back the tea and its 30."""
    _setting(cafe, "shop.tax_rate_bps", "1000")
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    billed = next(row for row in _lines(cafe, "invoice_lines", "invoice_id", sale["invoice_id"])
                  if row["order_line_id"] == tea["id"])
    assert (billed["tax_rate_bps"], billed["line_tax_cents"]) == ("1000", "30")
    status, body = _void(cafe, tea["id"])
    assert status == 200, body
    order = _get(cafe, "orders", sale["order_id"])
    assert (order["subtotal_cents"], order["tax_cents"], order["total_cents"]) == (
        "650", "65", "715")
    invoice = _get(cafe, "invoices", sale["invoice_id"])
    assert (invoice["total_cents"], invoice["balance_due_cents"]) == ("1045", "715")
    [note_id] = body["credit_note_ids"]
    note = _get(cafe, "invoices", note_id)
    assert (note["subtotal_cents"], note["tax_cents"], note["total_cents"]) == ("300", "30", "330")


def test_a_void_still_refuses_where_a_basket_discount_was_given(cafe):
    """How much of a basket discount an item carried, and whether the
    discount shrinks when the item comes off, is NOT settled by the owner's
    decisions (docs/logic-decisions.md, "Open: not settled by these decisions"):
    the void refuses and changes nothing rather than invent it."""
    _put(cafe, "promotions", id="pr1", code="TEN", kind="percent", value="1000",
         is_active="true", stacking="never")
    status, cart = cafe.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "soup", "quantity": "1"})
    assert status == 200, cart
    cafe.call("anon", "POST", "/objects/action_cart",
              {"action": "add", "product_id": "tea", "quantity": "1",
               "session_token": cart["session_token"]})
    status, sale = cafe.call("anon", "POST", "/objects/action_checkout",
                             {"session_token": cart["session_token"], "promo_code": "TEN",
                              "customer_email": "g@example.test", "fulfillment_method": "counter"})
    assert status == 200 and sale["discount_cents"] == 95, sale
    tea = _line_of(cafe, sale, "tea")
    before = _get(cafe, "invoices", sale["invoice_id"])
    status, body = _void(cafe, tea["id"])
    assert status == 409 and "discount" in body["error"], body
    assert _get(cafe, "invoices", sale["invoice_id"]) == before
    assert _get(cafe, "order_lines", tea["id"])["quantity"] == "1"


def test_a_customer_cannot_void(cafe):
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"], user="cust")
    assert status == 403, body
