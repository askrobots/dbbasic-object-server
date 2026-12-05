"""The counter café (hand-over stock, goodwill and remakes, books without a chart); see tests/corner_cup_helpers.py.

Split from the former tests/test_corner_cup.py: the Haiku "Corner Cup" simulation,
through the HTTP API in process, permission enforcement on."""

from __future__ import annotations

import pytest

import object_records
from scripts.try_package import Sandbox

from corner_cup_helpers import (  # noqa: F401
    PACKAGES,
    books_cafe,
    cafe,
    _get,
    _goodwill,
    _line_of,
    _on_hand,
    _paid_sale,
    _pay,
    _put,
    _rows,
    _run,
    _sell,
    _setting,
    _void,
)


# --- 5. counter and pickup sales move stock when handed over ------------------------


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
