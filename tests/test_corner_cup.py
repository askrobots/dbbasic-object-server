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

from contextlib import contextmanager
from pathlib import Path

import json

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


# --- 4. after payment, a correction is a new record citing the item ------------------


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


def test_a_cashier_takes_payment_at_the_counter(cafe):
    """Corner Cup's cashiers had no way to record the money they took
    except the owner's login. The action takes the open balance and the
    ledger still refuses a second payment over it."""
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "cash"})
    assert status == 200 and body["amount_cents"] == 650, body
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "100"})
    assert status == 409, body
    status, body = cafe.call("cust", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"]})
    assert status == 403, body


def test_a_paid_item_is_refunded_by_a_line_refund_that_cites_it(cafe):
    """The soup-for-salad case done right: the charge stays as it was, the
    refund names the item, how many, why and who approved it."""
    _setting(cafe, "counter.refund_approval_threshold_cents", "1000")
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    soup = _line_of(cafe, sale, "soup")
    status, body = _correct(cafe, soup["id"], note="made salad by mistake")
    assert status == 200, body
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["order_line_id"] == soup["id"] and refund["quantity"] == "1"
    assert refund["amount_cents"] == "650" and refund["reason_code"] == "wrong_item_by_staff"
    assert refund["invoice_line_id"]
    assert _get(cafe, "invoice_lines", refund["invoice_line_id"])["order_line_id"] == soup["id"]
    # The sale itself is untouched: what was charged stays true.
    assert _get(cafe, "order_lines", soup["id"])["unit_price_cents"] == "650"
    assert _get(cafe, "invoices", sale["invoice_id"])["total_cents"] == "950"
    # The same soup cannot be given back twice, by refund or credit note.
    status, body = _correct(cafe, soup["id"])
    assert status == 409 and "already corrected" in body["error"], body
    status, body = _correct(cafe, soup["id"], settle="credit_note")
    assert status == 409, body


@pytest.fixture()
def follows(monkeypatch):
    """Reactions on, the way a box running the daemon has them: replay the
    change log so system_invoice_status sees the storage-level writes the
    counter actions make. Returns a function that replays until quiet."""
    import object_change_dispatch

    def replay(box):
        for _ in range(8):
            outcome = object_change_dispatch.dispatch_pending(
                base_dir=box.data_dir, roots=[box.objects_dir])
            assert outcome["errors"] == 0, outcome["results"]
            if not outcome["processed"]:
                return
        raise AssertionError("change dispatch never went quiet")

    monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    return replay


def _money(box, invoice_id):
    invoice = _get(box, "invoices", invoice_id)
    return (invoice["status"], invoice["total_cents"], invoice["credited_cents"],
            invoice["amount_paid_cents"], invoice["balance_due_cents"])


def test_refunding_a_paid_item_is_a_credit_note_and_a_refund_so_nothing_is_dunned(cafe, follows):
    """Decision 1 (2026-11-30): a debt is cancelled only by a credit note,
    so "refund this soup" is a credit note (the soup is no longer owed) and
    a refund (the money goes back). The refund alone used to leave the soup
    owing on a bill the customer had paid, and the aging pass would have
    dunned them for it. Refund the rest and the invoice reads refunded."""
    follows(cafe)
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "0", "950", "0")
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 200, body
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["credit_note_id"] == body["credit_note_id"]
    note = _get(cafe, "invoices", body["credit_note_id"])
    assert (note["doc_type"], note["total_cents"]) == ("credit_note", "650")
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "650", "300", "0")
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], user="mo")
    assert status == 200, body
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("refunded", "950", "950", "0", "0")


def test_a_credit_note_on_a_paid_bill_reads_credit_owed_until_the_money_goes_back(cafe, follows):
    """A counter credit note on a fully paid invoice made balance_due
    negative and the status still said paid. Status follows the money: the
    shop owes the customer 300 (credit_owed) until a refund citing the
    credit note pays it out, and then the bill is simply paid for what was
    kept."""
    follows(cafe)
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], user="mo",
                            settle="credit_note", reason_code="quality")
    assert status == 200, body
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("credit_owed", "950", "300", "950", "-300")
    payment = next(p for p in _rows(cafe, "payments") if p["invoice_id"] == sale["invoice_id"])
    for amount, expected in (("301", 409), ("300", 201)):
        status, out = cafe.call("mo", "POST", "/collections/refunds/records",
                                {"payment_id": payment["id"], "amount_cents": amount,
                                 "refunded_on": "2026-11-30",
                                 "credit_note_id": body["credit_note_id"]})
        assert status == expected, out
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "300", "650", "0")


def test_a_payment_cannot_pay_what_a_credit_note_already_cancelled(cafe):
    """The overpayment ceiling knew refunds and not credit notes, so a bill
    of 950 with the tea voided (credited 300) took a payment of 950 and
    read 300 overpaid."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 200, body
    status, body = cafe.call("mo", "POST", "/collections/payments/records",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "950",
                              "method": "cash", "received_on": "2026-11-30"})
    assert status == 409 and "650" in body["error"], body
    _pay(cafe, sale["invoice_id"], amount="650")
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"


def test_a_cashier_needs_a_managers_approval_above_the_threshold(cafe):
    _setting(cafe, "counter.refund_approval_threshold_cents", "500")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    status, body = _correct(cafe, soup["id"])
    assert status == 403 and body["approval_required"] is True, body
    assert _rows(cafe, "refunds") == []
    # A cashier cannot approve themselves.
    status, body = cafe.call("cara", "POST", "/collections/counter_approvals/records",
                             {"kind": "refund", "order_line_id": soup["id"],
                              "max_amount_cents": "650"})
    assert status == 403, body
    status, approval = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                 {"kind": "refund", "order_line_id": soup["id"],
                                  "max_amount_cents": "650", "reason_code": "quality"})
    assert status == 201, approval
    approval_id = approval["record"]["id"] if "record" in approval else approval["id"]
    status, body = _correct(cafe, soup["id"], approval_id=approval_id, reason_code="quality")
    assert status == 200, body
    assert body["approved_by"] == "lee"
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["approved_by"] == "lee" and refund["approval_id"] == approval_id
    assert _get(cafe, "counter_approvals", approval_id)["used_for"] == f"refunds/{refund['id']}"


def test_a_manager_corrects_without_asking_anybody_and_is_named_the_approver(cafe):
    sale = _paid_sale(cafe, ("soup", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 200, body
    assert _get(cafe, "refunds", body["refund_id"])["approved_by"] == "mo"


def test_a_credit_note_names_the_invoice_and_the_item_it_credits(cafe):
    sale = _paid_sale(cafe, ("tea", "2"))
    tea = _line_of(cafe, sale, "tea")
    status, body = _correct(cafe, tea["id"], user="mo", settle="credit_note",
                            reason_code="quality")
    assert status == 200, body
    note = _get(cafe, "invoices", body["credit_note_id"])
    assert note["doc_type"] == "credit_note" and note["credits_invoice_id"] == sale["invoice_id"]
    assert note["total_cents"] == "300" and note["reason_code"] == "quality"
    [credit_line] = _lines(cafe, "invoice_lines", "invoice_id", note["id"])
    assert credit_line["order_line_id"] == tea["id"] and credit_line["line_total_cents"] == "300"
    # One tea left to correct, and no more.
    status, body = _correct(cafe, tea["id"], user="mo", quantity="2")
    assert status == 409, body
    status, body = _correct(cafe, tea["id"], user="mo", quantity="1")
    assert status == 200, body


def test_an_unpaid_item_is_voided_not_corrected(cafe):
    sale = _sell(cafe, ("soup", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 409 and "void" in body["error"], body


def test_a_refund_cannot_cite_an_item_of_another_sale_or_more_than_was_sold(cafe):
    """The ceiling is the ledger's locked check, so it holds for a
    manager's refund over the plain records API too."""
    first = _paid_sale(cafe, ("soup", "1"))
    second = _paid_sale(cafe, ("tea", "1"))
    payment = next(p for p in _rows(cafe, "payments") if p["invoice_id"] == first["invoice_id"])
    tea = _line_of(cafe, second, "tea")
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {"payment_id": payment["id"], "amount_cents": "300",
                              "refunded_on": "2026-11-30", "order_line_id": tea["id"],
                              "quantity": "1"})
    assert status == 409 and "not on the order" in body["error"], body
    soup = _line_of(cafe, first, "soup")
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {"payment_id": payment["id"], "amount_cents": "300",
                              "refunded_on": "2026-11-30", "order_line_id": soup["id"],
                              "quantity": "2"})
    assert status == 409 and "more than was sold" in body["error"], body


# --- 5. counter and pickup sales move stock when handed over ------------------------


def _on_hand(box, product_id):
    import object_stock
    return object_stock.total_quantity(product_id, base_dir=box.data_dir)


def _sales(box):
    return [m for m in _rows(box, "stock_moves") if m["reason"] == "sale"]


def _hand_over(box, sale, user="cara"):
    return box.call(user, "POST", "/objects/action_counter_hand_over",
                    {"order_id": sale["order_id"]})


def test_a_counter_sale_moves_stock_when_it_is_handed_over(cafe):
    """Corner Cup sold soup all day and the shelf never went down: only a
    shipment ever moved stock, and a counter sale has none."""
    _setting(cafe, "shop.stock_location", "shelf")
    _setting(cafe, "shop.customer_location", "cust")
    sale = _paid_sale(cafe, ("soup", "2"), ("tea", "1"))
    assert _on_hand(cafe, "soup") == 20
    status, body = _hand_over(cafe, sale)
    assert status == 200, body
    assert len(body["moved"]) == 2
    assert _on_hand(cafe, "soup") == 18 and _on_hand(cafe, "tea") == 19
    order = _get(cafe, "orders", sale["order_id"])
    assert order["status"] == "collected" and order["collected_at"]
    move = next(m for m in _sales(cafe) if m["product_id"] == "soup")
    assert move["unit_cost_cents"] == "200"
    assert f"orders/{sale['order_id']}:line/" in move["reference"]
    # Again: nothing more leaves.
    status, body = _hand_over(cafe, sale)
    assert status == 200 and body["moved"] == []
    assert _on_hand(cafe, "soup") == 18


def test_a_hand_over_refuses_without_a_stock_location_and_moves_nothing(cafe):
    sale = _paid_sale(cafe, ("soup", "1"))
    status, body = _hand_over(cafe, sale)
    assert status == 409 and "shop.stock_location" in body["error"], body
    assert _sales(cafe) == []
    assert _get(cafe, "orders", sale["order_id"])["status"] != "collected"


def test_an_unpaid_counter_sale_is_not_handed_over(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    sale = _sell(cafe, ("soup", "1"))
    status, body = _hand_over(cafe, sale)
    assert status == 409 and body["owed_cents"] == 650, body
    assert _sales(cafe) == []


def test_a_voided_item_is_not_handed_over(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 200, body
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"]})
    assert status == 200, body
    status, body = _hand_over(cafe, sale)
    assert status == 200, body
    assert [m["product_id"] for m in _sales(cafe)] == ["soup"]


def test_a_shipment_after_a_hand_over_does_not_take_the_goods_off_the_shelf_again(cafe):
    """Two paths to the same fact (the goods left): the shipment handler
    subtracts what a hand-over already moved for the line."""
    import object_execution
    import python_object_runtime
    _setting(cafe, "shop.stock_location", "shelf")
    sale = _paid_sale(cafe, ("soup", "2"))
    assert _hand_over(cafe, sale)[0] == 200
    soup = _line_of(cafe, sale, "soup")
    _put(cafe, "shipments", id="late-parcel", order_id=sale["order_id"],
         direction="outbound", status="open", service="ground", ship_to_name="Guest")
    _put(cafe, "shipment_lines", id="late-parcel-1", shipment_id="late-parcel",
         order_line_id=soup["id"], product_id="soup", description="Soup", quantity="2")
    for step in ("packed", "shipped"):
        object_records.update_collection_record("shipments", "late-parcel", {"status": step},
                                                base_dir=cafe.data_dir)
    outcome = object_execution.execute_object(
        python_object_runtime.PythonObjectRuntime(),
        object_execution.ObjectExecutionRequest(
            "system_order_fulfillment", method="EVENT",
            payload={"collection": "shipments", "record_id": "late-parcel",
                     "action": "update"}))
    assert outcome.ok, outcome
    assert _on_hand(cafe, "soup") == 18
    assert len(_sales(cafe)) == 1


def test_a_counter_hand_over_is_what_releases_an_online_hold():
    """The hold an online order keeps is its lines less what moved for
    them; a hand-over move names the order line, so it counts."""
    import object_reservations
    from decimal import Decimal
    moves = [{"reference": "orders/o1:line/l1 WEB-1", "quantity": "2"},
             {"reference": "shipments/s1:line/sl1", "quantity": "1"}]
    shipment_lines = [{"id": "sl1", "order_line_id": "l2", "quantity": "1"}]
    assert object_reservations.moved_by_line(moves, shipment_lines) == {
        "l1": Decimal("2"), "l2": Decimal("1")}


def test_setting_an_order_collected_moves_its_goods_when_reactions_run(monkeypatch):
    """The other door: a counter order marked collected over the API, with
    event handlers on, moves through system_counter_stock (same marker, so
    the hand-over and the reaction cannot both move it)."""
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    with Sandbox(PACKAGES) as box:
        box.add_user("shop", roles=["manager"])
        _setting(box, "shop.auto_fulfill", "false")
        _setting(box, "shop.stock_location", "shelf")
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _put(box, "products", id="soup", name="Soup", price_cents="650",
             product_type="physical", is_active="true")
        _put(box, "stock_moves", product_id="soup", to_location_id="shelf",
             quantity="5", reason="purchase", unit_cost_cents="200")
        sale = _sell(box, ("soup", "1"), method="counter")
        _pay(box, sale["invoice_id"], user="shop")
        for step in ("confirmed", "preparing", "ready", "collected"):
            current = _get(box, "orders", sale["order_id"])["status"]
            if current == step:
                continue
            status, body = box.call("shop", "PUT", f"/collections/orders/records/{sale['order_id']}",
                                    {"status": step})
            assert status == 200, (step, body)
        assert _on_hand(box, "soup") == 4


# --- 6. goodwill is not a refund; a remake links three records -----------------------


def _goodwill(box, user="lee", **row):
    row.setdefault("form", "free_item")
    row.setdefault("value_cents", "300")
    row.setdefault("reason_code", "goodwill")
    status, body = box.call(user, "POST", "/collections/goodwill/records", row)
    return status, (body.get("record", body) if isinstance(body, dict) else body)


def test_goodwill_records_a_kindness_without_saying_the_charge_was_wrong(cafe):
    """'Charged correctly, goodwill given' had no shape except a refund or
    an edit of the sale, both of which say the price was a mistake."""
    sale = _paid_sale(cafe, ("soup", "1"))
    status, given = _goodwill(cafe, order_id=sale["order_id"], customer_email="guest@example.test",
                              note="waited twenty minutes")
    assert status == 201, given
    assert given["owner_id"] == "lee" and given["charge_was_correct"] == "true"
    assert given["customer_wording"] == "This one is on us."
    # The sale is exactly as charged and nothing was refunded.
    assert _get(cafe, "invoices", sale["invoice_id"])["total_cents"] == "650"
    assert _rows(cafe, "refunds") == []
    # A cashier cannot give goodwill; a reason not for goodwill is refused.
    assert _goodwill(cafe, user="cara")[0] == 403
    status, body = _goodwill(cafe, reason_code="wrong_item_by_staff")
    assert status == 422, body
    # Not rewritten afterwards by the manager who gave it.
    status, body = cafe.call("lee", "PUT", f"/collections/goodwill/records/{given['id']}",
                             {"value_cents": "3000"})
    assert status in (403, 404), body


def test_goodwill_paid_as_money_is_a_refund_capped_by_its_value(cafe):
    sale = _paid_sale(cafe, ("soup", "1"))
    status, given = _goodwill(cafe, user="mo", form="money_back", value_cents="200",
                              order_id=sale["order_id"])
    assert status == 201, given
    payment = next(p for p in _rows(cafe, "payments") if p["invoice_id"] == sale["invoice_id"])
    refund = {"payment_id": payment["id"], "refunded_on": "2026-11-30",
              "reason_code": "goodwill", "goodwill_id": given["id"]}
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {**refund, "amount_cents": "150"})
    assert status == 201, body
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {**refund, "amount_cents": "100"})
    assert status == 409 and "approved for 200" in body["error"], body


def test_a_remake_links_the_original_line_a_waste_move_and_a_zero_priced_ticket_line(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    status, body = cafe.call("cara", "POST", "/objects/action_counter_remake",
                             {"order_line_id": soup["id"], "reason_code": "quality",
                              "note": "too salty"})
    assert status == 200, body
    remake = _get(cafe, "remakes", body["remake_id"])
    ticket = _get(cafe, "order_lines", remake["remake_line_id"])
    waste = _get(cafe, "stock_moves", remake["waste_move_id"])
    assert remake["original_line_id"] == soup["id"] and remake["owner_id"] == "cara"
    assert ticket["unit_price_cents"] == "0" and ticket["remake_of_line_id"] == soup["id"]
    assert waste["reason"] == "waste" and waste["quantity"] == "1"
    assert waste["unit_cost_cents"] == "200"
    # The bill is untouched, and the shelf goes down by exactly the two
    # soups the kitchen used once the order is handed over.
    assert _get(cafe, "invoices", sale["invoice_id"])["total_cents"] == "650"
    assert _on_hand(cafe, "soup") == 19
    assert _hand_over(cafe, sale)[0] == 200
    assert _on_hand(cafe, "soup") == 18


def test_a_remake_after_the_hand_over_wastes_the_new_unit_not_a_third(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    sale = _paid_sale(cafe, ("soup", "1"))
    assert _hand_over(cafe, sale)[0] == 200
    assert _on_hand(cafe, "soup") == 19
    soup = _line_of(cafe, sale, "soup")
    status, body = cafe.call("cara", "POST", "/objects/action_counter_remake",
                             {"order_line_id": soup["id"], "reason_code": "quality"})
    assert status == 200, body
    assert body["waste_counts_for_line"] == body["remake_line_id"]
    assert _on_hand(cafe, "soup") == 18
    assert _hand_over(cafe, sale)[1].get("moved") == []
    assert _on_hand(cafe, "soup") == 18


# --- 7. books with no chart of accounts refuse loudly -------------------------------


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


def test_waste_with_settings_but_no_chart_writes_no_empty_journal(books_cafe):
    """Corner Cup set the inventory account settings on a box with no chart
    of accounts: every waste move left an EMPTY draft journal behind (the
    header landed, the lines were refused) and nothing said so."""
    box = books_cafe
    _setting(box, "inventory.journal.inventory_account", "1300")
    _setting(box, "inventory.journal.shrinkage_account", "5200")
    box.add_user("shop", roles=["manager"])
    status, move = box.call("shop", "POST", "/collections/stock_moves/records",
                            {"product_id": "soup", "from_location_id": "shelf",
                             "quantity": "1", "reason": "waste", "unit_cost_cents": "200",
                             "owner_id": "shop"})
    assert status == 201, move
    assert _rows(box, "fin_journals") == []
    move_id = move["record"]["id"] if "record" in move else move["id"]
    result = _run("system_stock_books", collection="stock_moves", record_id=move_id,
                  action="create")
    assert result["ok"] is False and sorted(result["missing_accounts"]) == ["1300", "5200"]
    assert "chart of accounts" in result["error"]
    assert _rows(box, "fin_journals") == []


def test_waste_with_no_account_settings_says_which_settings_it_needs(books_cafe):
    box = books_cafe
    move = _put(box, "stock_moves", product_id="soup", from_location_id="shelf",
                quantity="1", reason="waste", unit_cost_cents="200")
    result = _run("system_stock_books", collection="stock_moves", record_id=move["id"],
                  action="create")
    assert result["ok"] is False
    assert "inventory.journal.inventory_account" in result["needs_settings"]
    assert "inventory.journal.inventory_account" in result["error"]


def test_a_refund_with_no_account_settings_says_which_settings_it_needs(books_cafe):
    box = books_cafe
    sale = _sell(box, ("soup", "1"))
    _pay(box, sale["invoice_id"])
    payment = _rows(box, "payments")[0]
    refund = _put(box, "refunds", payment_id=payment["id"], invoice_id=sale["invoice_id"],
                  amount_cents="100", refunded_on="2026-11-30")
    result = _run("system_books", collection="refunds", record_id=refund["id"], action="create")
    assert result["ok"] is False
    assert result["needs_settings"] == ["payments.journal.cash_account",
                                        "payments.journal.revenue_account"]
    assert _rows(box, "fin_journals") == []


# --- 8. the waste log ----------------------------------------------------------------


def _waste(box, user="cara", **payload):
    payload.setdefault("reason_code", "quality")
    return box.call(user, "POST", "/objects/action_counter_waste", payload)


def test_waste_by_count_moves_stock_and_says_who_why_and_what_it_cost(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="3",
                          destination="compost", note="burnt pot")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["owner_id"] == "cara" and row["reason_code"] == "quality"
    assert row["estimated_cost_cents"] == "600" and row["destination"] == "compost"
    move = _get(cafe, "stock_moves", row["stock_move_id"])
    assert move["reason"] == "waste" and move["quantity"] == "3"
    assert _on_hand(cafe, "soup") == 17


def test_waste_by_weight_estimates_a_cost_per_kilo_and_moves_no_stock(cafe):
    _setting(cafe, "counter.waste_cost_per_kg_cents", "400")
    _setting(cafe, "counter.waste_cost_per_kg_cents.coffee_grounds", "50")
    status, body = _waste(cafe, mode="weight", category="peelings", weight_grams="2250",
                          destination="digester")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["estimated_cost_cents"] == "900" and row["cost_per_kg_cents"] == "400"
    assert not row.get("stock_move_id")
    status, body = _waste(cafe, mode="weight", category="coffee_grounds", weight_grams="3000")
    assert body["estimated_cost_cents"] == 150
    assert [m for m in _rows(cafe, "stock_moves") if m["reason"] == "waste"] == []


def test_weight_with_no_cost_per_kilo_is_recorded_without_pretending_it_cost_nothing(cafe):
    status, body = _waste(cafe, mode="weight", category="peelings", weight_grams="1000")
    assert status == 200, body
    assert body["estimated_cost_cents"] is None and "counter.waste_cost_per_kg_cents" in body["warnings"][0]
    assert not _get(cafe, "waste_logs", body["waste_log_id"]).get("estimated_cost_cents")


def test_a_destination_needing_a_licence_is_recorded_and_warned_about_never_judged(cafe):
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="animal_feed", needs_licence="true")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["needs_licence"] == "true" and "none was recorded" in row["licence_warning"]
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="rendering", needs_licence="true",
                          licence_number="ABP-123", licence_expires_on="2020-01-31")
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["licence_number"] == "ABP-123" and "expired on 2020-01-31" in row["licence_warning"]
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="rendering", needs_licence="true",
                          licence_number="ABP-123", licence_expires_on="2099-01-31")
    assert _get(cafe, "waste_logs", body["waste_log_id"])["licence_warning"] == ""


def test_waste_needs_a_waste_reason_a_stock_location_and_staff(cafe):
    status, body = _waste(cafe, mode="count", product_id="soup", reason_code="goodwill")
    assert status == 422, body
    status, body = _waste(cafe, mode="count", product_id="soup")
    assert status == 409 and "shop.stock_location" in body["error"], body
    assert _rows(cafe, "waste_logs") == []
    status, body = _waste(cafe, user="cust", mode="weight", category="x", weight_grams="1")
    assert status == 403, body
    status, body = _waste(cafe, mode="weight", category="x", weight_grams="1", destination="river")
    assert status == 400, body


def test_waste_says_when_the_books_will_not_receive_it(books_cafe):
    box = books_cafe
    box.add_user("cara", roles=["cashier"])
    _setting(box, "shop.stock_location", "shelf")
    status, body = _waste(box, mode="count", product_id="soup", quantity="1")
    assert status == 200, body
    assert "inventory.journal.inventory_account" in body["books_warning"]
    _setting(box, "inventory.journal.inventory_account", "1300")
    _setting(box, "inventory.journal.shrinkage_account", "5200")
    status, body = _waste(box, mode="count", product_id="soup", quantity="1")
    assert "has no account" in body["books_warning"]


# --- 9. managers read the history, with the reason; complaints per customer ---------


def _history(box, user, **payload):
    return box.call(user, "POST", "/objects/action_counter_history", payload)


def test_a_manager_reads_who_voided_what_and_why_without_the_admin_token(cafe):
    """The change log was admin-token only and never said why: Corner
    Cup's managers borrowed the owner's login to ask who changed a line."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    tea = _line_of(cafe, sale, "tea")
    assert _void(cafe, tea["id"], note="changed their mind")[0] == 200
    status, body = _history(cafe, "lee", collection="order_lines", record_id=tea["id"])
    assert status == 200, body
    [void] = [c for c in body["changes"] if c["action"] == "update"]
    assert void["actor"] == "action_counter_void:cara"
    assert void["message"] == "void (customer_error): changed their mind"
    status, body = _history(cafe, "lee", collection="invoice_lines")
    assert any(c["message"].startswith("void (customer_error)") for c in body["changes"])
    # A cashier reads the records but not their history; nobody reads the
    # history of a collection outside the shop's sales through this door.
    assert _history(cafe, "cara", collection="order_lines")[0] == 403
    assert _history(cafe, "lee", collection="app_settings")[0] == 400


def test_the_history_hides_a_field_the_caller_may_not_read(cafe):
    """A shift lead who may open an order but not its customer's name must not
    read the name in the history either, nor see that it changed."""
    schema_path = cafe.data_dir / "schemas" / "orders.json"
    schema = json.loads(schema_path.read_text())
    for field in schema["fields"]:
        if field["name"] == "customer_name":
            field["permissions"] = {"role:shift_lead": "hidden"}
    schema_path.write_text(json.dumps(schema))
    order = _put(cafe, "orders", number="O-7", customer_name="Mrs Vane")
    object_records.update_collection_record(
        "orders", order["id"], {"customer_name": "Mrs Vane-Tempest", "number": "O-8"},
        base_dir=cafe.data_dir, actor="mo")
    assert "customer_name" not in cafe.call("lee", "GET", f"/collections/orders/records/{order['id']}")[1]["record"]
    status, body = _history(cafe, "lee", collection="orders", record_id=order["id"])
    assert status == 200 and body["changes"]
    assert "Vane" not in json.dumps(body)
    [update] = [c for c in body["changes"] if c["action"] == "update"]
    assert update["changed_fields"] == ["number"]
    # the manager's role is not restricted: they read it all
    status, body = _history(cafe, "mo", collection="orders", record_id=order["id"])
    assert "Vane-Tempest" in json.dumps(body)


def test_the_history_is_whole_when_permissions_are_not_enforced():
    """The records API serves the same caller every field with enforcement
    off, so the history is not narrower."""
    with _cafe_box(enforce=False) as box:
        schema_path = box.data_dir / "schemas" / "orders.json"
        schema = json.loads(schema_path.read_text())
        for field in schema["fields"]:
            if field["name"] == "customer_name":
                field["permissions"] = {"role:shift_lead": "hidden"}
        schema_path.write_text(json.dumps(schema))
        order = _put(box, "orders", number="O-7", customer_name="Mrs Vane")
        status, body = _history(box, "lee", collection="orders", record_id=order["id"])
        assert status == 200 and "Mrs Vane" in json.dumps(body)


def test_the_history_shows_only_records_the_caller_may_read(cafe):
    _put(cafe, "orders", number="PO-9", customer_name="Mill", doc_type="purchase")
    cafe.add_user("stranger", roles=["shift_lead"])
    status, body = _history(cafe, "stranger", collection="orders")
    assert status == 200 and body["changes"]          # staff read every order
    cafe.add_user("nobody")
    status, body = cafe.call("nobody", "POST", "/objects/action_counter_history",
                             {"collection": "orders"})
    assert status == 403, body


def test_an_http_write_can_say_why_and_the_history_keeps_it(cafe):
    import asyncio
    from scripts import try_package
    cafe.add_user("shop", roles=["manager"])
    sale = _sell(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    headers = cafe.headers("shop") + [("x-dbbasic-change-reason", "no croutons, allergy")]
    status, _ = asyncio.run(try_package._asgi(
        f"/collections/order_lines/records/{soup['id']}", "PUT", "",
        b'{"line_note": "no croutons"}', headers))
    assert status == 200
    status, body = _history(cafe, "mo", collection="order_lines", record_id=soup["id"])
    assert body["changes"][0]["message"] == "no croutons, allergy"


def test_complaints_per_customer_per_month(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    regular = _paid_sale(cafe, ("soup", "1"), ("tea", "1"), email="Reg@Example.test")
    other = _paid_sale(cafe, ("tea", "1"), email="once@example.test")
    assert _correct(cafe, _line_of(cafe, regular, "soup")["id"], user="mo",
                    reason_code="quality")[0] == 200
    assert cafe.call("cara", "POST", "/objects/action_counter_remake",
                     {"order_line_id": _line_of(cafe, regular, "tea")["id"],
                      "reason_code": "quality"})[0] == 200
    assert _goodwill(cafe, order_id=regular["order_id"])[0] == 201
    _put(cafe, "disputes", kind="product", order_id=other["order_id"],
         customer_email="once@example.test", summary="Cold tea")
    status, body = cafe.call("mo", "POST", "/objects/action_counter_customer_history", {})
    assert status == 200, body
    top, second = body["customers"]
    assert top["customer"] == "reg@example.test" and top["complaints"] == 3
    [month] = top["months"]
    assert (month["refunds"], month["refunded_cents"], month["remakes"], month["goodwill"]) == (
        1, 650, 1, 1)
    assert second == {"customer": "once@example.test", "complaints": 1,
                      "months": [{**second["months"][0], "disputes": 1, "complaints": 1}]}
    status, body = cafe.call("mo", "POST", "/objects/action_counter_customer_history",
                             {"customer_email": "once@example.test"})
    assert [c["customer"] for c in body["customers"]] == ["once@example.test"]
    assert cafe.call("cara", "POST", "/objects/action_counter_customer_history", {})[0] == 403


# --- 10. the action is the grant, so each action checks its own scope ---------------
#
# The counter actions write payments, credit notes, refunds and stock moves
# pointing at records the caller may only read; that is deliberate (see
# counter_pay's docstring and docs/permissions-model.md "Pointing at a record
# you may not act on"). So the action, not the relation check, says who it is
# for and what it may touch. A reviewer showed on 0.8.0 that it did not:
# with enforcement off a plain user ran them, and a cashier paid draft and
# void invoices.


def _counter_actions():
    import json
    manifest = json.loads((ROOT / "packages" / "app-counter" / "dbbasic-package.json")
                          .read_text(encoding="utf-8"))
    return sorted(o["id"] for o in manifest["objects"] if o["id"].startswith("action_"))


_WRITTEN = ("payments", "refunds", "invoices", "invoice_lines", "order_lines", "orders",
            "stock_moves", "waste_logs", "remakes", "counter_approvals")


def _snapshot(box):
    import object_collections
    out = {}
    for collection in _WRITTEN:
        try:
            out[collection] = sorted(
                (row["id"], object_records.compute_record_rev(row)) for row in _rows(box, collection))
        except object_collections.CollectionNotFoundError:
            out[collection] = []
    return out


def _customer_sale(box):
    """A counter sale whose order, lines and invoice a plain user (cust)
    owns, as a signed-in customer's own order is: owning them is what let
    one void and pay with enforcement off."""
    sale = _sell(box, ("soup", "2"), email="cust@example.test")
    for collection, rows in (("orders", [_get(box, "orders", sale["order_id"])]),
                             ("order_lines", _lines(box, "order_lines", "order_id", sale["order_id"])),
                             ("invoices", [_get(box, "invoices", sale["invoice_id"])])):
        for row in rows:
            object_records.update_collection_record(collection, row["id"], {"owner_id": "cust"},
                                                    base_dir=box.data_dir)
    return sale


@pytest.mark.parametrize("enforce", [True, False], ids=["enforcement-on", "enforcement-off"])
def test_a_plain_user_is_refused_every_counter_action(enforce):
    with _cafe_box(enforce) as box:
        _setting(box, "shop.stock_location", "shelf")
        sale = _customer_sale(box)
        line = _lines(box, "order_lines", "order_id", sale["order_id"])[0]
        _put(box, "invoices", id="own-bill", number="B-1", total_cents="5000",
             status="sent", owner_id="cust", customer_name="Cust")
        payloads = {
            "action_counter_pay": {"invoice_id": "own-bill", "method": "cash"},
            "action_counter_void": {"order_line_id": line["id"], "reason_code": "customer_error"},
            "action_counter_correct": {"order_line_id": line["id"], "reason_code": "quality"},
            "action_counter_remake": {"order_line_id": line["id"], "reason_code": "quality"},
            "action_counter_waste": {"mode": "count", "product_id": "soup", "quantity": "1",
                                     "reason_code": "quality"},
            "action_counter_hand_over": {"order_id": sale["order_id"]},
            "action_counter_history": {"collection": "orders"},
            "action_counter_customer_history": {},
        }
        # A new action in the package must be added here, with its own check.
        assert sorted(payloads) == _counter_actions()
        before = _snapshot(box)
        for object_id, payload in payloads.items():
            status, body = box.call("cust", "POST", f"/objects/{object_id}", payload)
            assert status == 403, (object_id, body)
        assert _snapshot(box) == before
        # Staff still run them whichever way enforcement is set.
        status, body = box.call("cara", "POST", "/objects/action_counter_pay",
                                {"order_id": sale["order_id"]})
        assert status == 200 and body["amount_cents"] == 1300, body
        status, body = box.call("lee", "POST", "/objects/action_counter_history",
                                {"collection": "orders"})
        assert status == 200, body


def test_a_role_the_rules_do_not_name_for_an_action_is_refused_with_enforcement_off():
    """The roles come from the installed rules for each action: a cashier
    runs the till but does not read the history, enforcement or not."""
    with _cafe_box(enforce=False) as box:
        assert box.call("cara", "POST", "/objects/action_counter_history",
                        {"collection": "orders"})[0] == 403
        assert box.call("cara", "POST", "/objects/action_counter_customer_history", {})[0] == 403
        assert box.call("admin", "POST", "/objects/action_counter_customer_history", {})[0] == 200


def test_a_cashier_pays_only_an_issued_bill_with_money_open(cafe):
    """0.8.0 skipped the issued filter when it was handed an invoice_id: a
    cashier recorded a 500,000 cash payment on a draft, a void and a credit
    note. All of them now get the answer a missing id gets, and nothing is
    written."""
    _put(cafe, "invoices", id="b2b-draft", number="B-1", total_cents="500000",
         status="draft", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-void", number="B-2", total_cents="500000",
         status="void", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-credit", number="CN-1", total_cents="500000",
         status="sent", doc_type="credit_note", owner_id="mo", customer_name="Big Client")
    _put(cafe, "invoices", id="b2b-quote", number="Q-1", total_cents="500000",
         status="sent", doc_type="quote", owner_id="mo", customer_name="Big Client")
    before = _snapshot(cafe)
    status, missing = cafe.call("cara", "POST", "/objects/action_counter_pay",
                                {"invoice_id": "no-such-bill", "amount_cents": "500000"})
    assert status == 404, missing
    for invoice_id in ("b2b-draft", "b2b-void", "b2b-credit", "b2b-quote"):
        for user in ("cara", "mo"):
            assert cafe.call(user, "POST", "/objects/action_counter_pay",
                             {"invoice_id": invoice_id, "amount_cents": "500000",
                              "method": "cash"}) == (404, missing), (invoice_id, user)
    assert _snapshot(cafe) == before
    # A normal sale still takes its payment, and not more than is open.
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "651"})
    assert status == 409, body
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"]})
    assert status == 200 and body["amount_cents"] == 650, body


def test_the_owner_role_takes_payment_at_the_counter(cafe):
    """The owner role reads invoices and has no update on them, as every
    counter role; reading is what the action needs, so the owner pays."""
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("own", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "card"})
    assert status == 200 and body["amount_cents"] == 650, body
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"


def _plant_blanket_approval(box, **row):
    """An approval naming no item, as 0.8.0 accepted and a box upgraded
    from it may still hold: written under the old schema, then the schema
    put back."""
    import json
    path = box.data_dir / "schemas" / "counter_approvals.json"
    shipped = path.read_text(encoding="utf-8")
    old = json.loads(shipped)
    for field in old["fields"]:
        field.get("validation", {}).pop("required_when", None)
    path.write_text(json.dumps(old), encoding="utf-8")
    try:
        return object_records.create_collection_record(
            "counter_approvals", {"kind": "correction", "max_amount_cents": "99999999", **row},
            base_dir=box.data_dir)
    finally:
        path.write_text(shipped, encoding="utf-8")


def test_an_approval_names_the_item_it_approves(cafe):
    """0.8.0 accepted an approval with no item and a huge limit (201), and
    the action honoured it for any item. One is now refused at creation,
    and one already on file is not honoured."""
    _setting(cafe, "counter.refund_approval_threshold_cents", "0")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    for kind in ("correction", "refund", "credit_note", "remake", "goodwill"):
        status, body = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                 {"kind": kind, "max_amount_cents": "99999999"})
        assert status == 400 and "order_line_id" in str(body), (kind, body)
    assert _rows(cafe, "counter_approvals") == []
    planted = _plant_blanket_approval(cafe, owner_id="lee")
    before = _snapshot(cafe)
    status, body = _correct(cafe, soup["id"], approval_id=planted["id"], reason_code="quality")
    assert status == 403 and "does not name the item" in body["error"], body
    assert _snapshot(cafe) == before
    assert not _get(cafe, "counter_approvals", planted["id"]).get("used_at")
    # One naming the item still works.
    status, approval = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                 {"kind": "refund", "order_line_id": soup["id"],
                                  "max_amount_cents": "650"})
    assert status == 201, approval
    approval_id = approval["record"]["id"] if "record" in approval else approval["id"]
    status, body = _correct(cafe, soup["id"], approval_id=approval_id, reason_code="quality")
    assert status == 200 and body["approved_by"] == "lee", body


def _approve_waste(box, user="lee", **row):
    status, body = box.call(user, "POST", "/collections/counter_approvals/records",
                            {"kind": "waste", **row})
    return status, (body.get("record", body) if isinstance(body, dict) else body)


def test_a_cashier_writes_off_a_few_alone_and_more_with_an_approval(cafe):
    """0.8.0 let a cashier write off any quantity alone (19 of 20 soups on
    the shelf). Up to counter.waste_approval_quantity (unset: 3, what the
    counter bins in an ordinary entry) needs nobody; above it, a waste
    approval naming the product, spent once."""
    _setting(cafe, "shop.stock_location", "shelf")
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="3")
    assert status == 200, body
    before = _snapshot(cafe)
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="4")
    assert status == 403 and body["approval_required"] is True, body
    assert _snapshot(cafe) == before
    # An approval must name the product and how many.
    assert _approve_waste(cafe, max_quantity="10")[0] == 400
    assert _approve_waste(cafe, product_id="soup")[0] == 400
    assert _approve_waste(cafe, user="cara", product_id="soup", max_quantity="10")[0] == 403
    status, tea_ok = _approve_waste(cafe, product_id="tea", max_quantity="10")
    assert status == 201, tea_ok
    status, small = _approve_waste(cafe, product_id="soup", max_quantity="5")
    assert status == 201, small
    status, approval = _approve_waste(cafe, product_id="soup", max_quantity="10")
    assert status == 201, approval
    sale = _sell(cafe, ("soup", "1"))
    status, refund_ok = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                  {"kind": "correction", "max_amount_cents": "99999",
                                   "order_line_id": _line_of(cafe, sale, "soup")["id"]})
    assert status == 201, refund_ok
    refund_ok = refund_ok["record"]
    before = _snapshot(cafe)
    for wrong in (tea_ok, small, refund_ok):
        status, body = _waste(cafe, mode="count", product_id="soup", quantity="10",
                              approval_id=wrong["id"])
        assert status == 403, (wrong, body)
    assert _snapshot(cafe) == before
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="10",
                          approval_id=approval["id"])
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["approval_id"] == approval["id"] and row["quantity"] == "10"
    assert _get(cafe, "counter_approvals", approval["id"])["used_for"] == f"waste_logs/{row['id']}"
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="4",
                          approval_id=approval["id"])
    assert status == 403 and "already been used" in body["error"], body
    # A shift lead approves their own, as with corrections.
    assert _waste(cafe, user="lee", mode="count", product_id="soup", quantity="4")[0] == 200


def test_the_waste_limit_is_a_setting_and_fails_closed(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    _setting(cafe, "counter.waste_approval_quantity", "1")
    assert _waste(cafe, mode="count", product_id="soup", quantity="1")[0] == 200
    assert _waste(cafe, mode="count", product_id="soup", quantity="2")[0] == 403
    [setting] = [r for r in _rows(cafe, "app_settings")
                 if r["key"] == "counter.waste_approval_quantity"]
    object_records.update_collection_record("app_settings", setting["id"], {"value": "lots"},
                                            base_dir=cafe.data_dir)
    assert _waste(cafe, mode="count", product_id="soup", quantity="1")[0] == 403


def test_waste_reads_the_product_as_the_action_and_confirms_no_ids():
    """0.8.0 read the product unchecked for any signed-in caller, and its
    404 named the id, so anybody could confirm which products exist. The
    action is the grant: a staff member wastes a product they cannot read
    over the record API (no read grant on products was added for this), a
    caller who is not staff is refused before any product lookup, and a
    missing id gets one answer, the same for every staff role. A deny rule
    the box writes for a role on a product still wins."""
    import dataclasses
    import object_permission_store
    import object_permissions
    for enforce in (True, False):
        with _cafe_box(enforce) as box:
            _setting(box, "shop.stock_location", "shelf")
            # The till cannot read the catalogue over the record API...
            import object_access
            till = object_access.Access({"user_id": "cara", "roles": ["cashier"]},
                                        base_dir=box.data_dir)
            assert till.get("products", "soup") is None
            if enforce:
                assert box.call("cara", "GET", "/collections/products/records/soup")[0] in (403, 404)
            # ...and still writes off what it binned.
            status, body = _waste(box, mode="count", product_id="soup", quantity="1")
            assert status == 200, (enforce, body)
            before = _snapshot(box)
            answers = {}
            for user in ("cara", "lee", "mo", "own"):
                status, body = _waste(box, user=user, mode="count",
                                      product_id="no-such-product", quantity="1")
                assert status == 404 and "no-such-product" not in body["error"], body
                answers[user] = body
            assert len({repr(b) for b in answers.values()}) == 1, answers
            # Not staff: the same 403 for a real product and a missing one.
            real = _waste(box, user="cust", mode="count", product_id="soup", quantity="1")
            missing = _waste(box, user="cust", mode="count", product_id="no-such-product",
                             quantity="1")
            assert real[0] == 403 and real == missing, (enforce, real, missing)
            assert _snapshot(box) == before
            # A deny rule naming the cashier for one product wins, and reads
            # as a missing product.
            policy = object_permission_store.load_policy(box.data_dir)
            hidden = object_permissions.rule_from_dict(
                {"effect": "deny", "principal": "role:cashier", "actions": ["read"],
                 "collection": "products", "row_filter": {"id": "tea"},
                 "reason": "a product the till does not touch"})
            object_permission_store.save_policy(
                dataclasses.replace(policy, rules=policy.rules + (hidden,)), box.data_dir)
            assert _waste(box, mode="count", product_id="tea", quantity="1") == (
                404, answers["cara"])
            assert _snapshot(box) == before
            assert _waste(box, user="lee", mode="count", product_id="tea", quantity="1")[0] == 200
