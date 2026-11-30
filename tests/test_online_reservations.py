"""An online order holds its goods from checkout (the owner's decision).

"if i order online and drive to the damn store i expect it to still be
there when i arrive" -- Dan, 2026-11-30.

Found by a simulated race (a Haiku shopper swarm): action_checkout's stock
gate summed stock_moves and subtracted no open order, and stock moves only
when money arrives, so ONE unit was sold to two orders and THREE to ten --
not only under a race, sequential checkouts did it too.

Everything here goes through the HTTP API in-process
(scripts/try_package.py's Sandbox, permission enforcement on), the way a
shopper and an operator would. The races run real threads released by a
barrier; the window between the gate's read and the line's write is
widened with a short sleep where the natural one is too narrow to hit, so
the lock -- not luck -- is what each passing run proves.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import object_pickup
import object_records
import object_reservations
import object_stock
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


# --- the shop -------------------------------------------------------------------


@pytest.fixture()
def shop():
    with Sandbox(["app-shop", "app-pickup", "app-payments", "app-settings"]) as box:
        _put(box, "locations", id="shelf", name="Shelf", location_type="warehouse")
        _put(box, "locations", id="cust", name="Customers", location_type="customer")
        _stock_product(box, "mug", on_hand=1)
        yield box


def _put(box, collection, **row):
    row.setdefault("owner_id", "shop")
    return object_records.create_collection_record(collection, row, base_dir=box.data_dir)


def _stock_product(box, product_id, *, on_hand, **fields):
    _put(box, "products", id=product_id, name=product_id.title(), price_cents="1000",
         product_type="physical", is_active="true", **fields)
    if on_hand:
        _put(box, "stock_moves", product_id=product_id, to_location_id="shelf",
             quantity=str(on_hand), reason="purchase", unit_cost_cents="400")


def _setting(box, key, value):
    status, body = box.call("admin", "POST", "/collections/app_settings/records",
                            {"key": key, "value": value})
    assert status == 201, body


def _buy(box, product_id="mug", quantity="1", **checkout):
    """One shopper: a fresh basket, one line, a checkout. (status, body)."""
    status, cart = box.call("anon", "POST", "/objects/action_cart",
                            {"action": "add", "product_id": product_id,
                             "quantity": quantity})
    assert status == 200, cart
    checkout.setdefault("customer_email", "buyer@example.test")
    return box.call("anon", "POST", "/objects/action_checkout",
                    {"session_token": cart["session_token"], **checkout})


def _rows(box, collection):
    return object_records.read_collection_records(collection, base_dir=box.data_dir)


def _orders(box):
    return [row for row in _rows(box, "orders") if row.get("reserves_stock") == "true"]


def _available(box, product_id="mug"):
    on_hand = object_stock.total_quantity(product_id, base_dir=box.data_dir)
    held = object_reservations.read_holds(box.data_dir).get(product_id, Decimal(0))
    return on_hand - held


def _age(box, order_id, minutes):
    raised = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    object_records.update_collection_record(
        "orders", order_id, {"created_at": raised.isoformat().replace("+00:00", "Z")},
        base_dir=box.data_dir, preserve_read_only=True)


def _slot(box, slot_id, *, starts_in, length=15):
    start = (datetime.now() + timedelta(minutes=starts_in)).replace(microsecond=0)
    _put(box, "pickup_slots", id=slot_id, starts_at=start.isoformat(),
         ends_at=(start + timedelta(minutes=length)).isoformat(),
         capacity="50", orders_taken="0", is_open="true")


# --- the bug, sequentially -------------------------------------------------------


def test_the_last_unit_is_not_sold_to_a_second_online_order(shop):
    """The bug as found: two shoppers, one after the other, one mug. The
    first order is unpaid -- its stock has not moved -- and the second
    shopper was sold the same mug."""
    status, first = _buy(shop)
    assert status == 200, first
    status, second = _buy(shop)
    assert status == 409, second
    assert second["unavailable"][0]["product_id"] == "mug"
    assert second["unavailable"][0]["available"] == "0"
    assert len(_orders(shop)) == 1


def test_three_units_go_to_three_of_ten_shoppers(shop):
    _stock_product(shop, "lamp", on_hand=3)
    answers = [_buy(shop, "lamp") for _ in range(10)]
    assert [status for status, _ in answers].count(200) == 3
    assert [status for status, _ in answers].count(409) == 7
    assert _available(shop, "lamp") == 0


def test_the_order_is_stamped_as_reserving(shop):
    status, body = _buy(shop)
    assert status == 200
    order = object_records.get_collection_record("orders", body["order_id"],
                                                 base_dir=shop.data_dir)
    assert order["reserves_stock"] == "true"


def test_two_lines_of_one_product_share_one_shelf(shop):
    """A basket of one mug with a note and one without: two lines, one
    shelf. Each line used to be checked against the whole of it."""
    status, cart = shop.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "mug"})
    token = cart["session_token"]
    status, cart = shop.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "mug",
                              "line_note": "gift wrap", "session_token": token})
    assert len(cart["lines"]) == 2
    status, body = shop.call("anon", "POST", "/objects/action_checkout",
                             {"session_token": token,
                              "customer_email": "b@example.test"})
    assert status == 409, body
    assert _orders(shop) == []


# --- the race --------------------------------------------------------------------


def race(n, fn):
    barrier = threading.Barrier(n)
    results = [None] * n
    errors = []

    def worker(i):
        try:
            barrier.wait(timeout=20)
            results[i] = fn(i)
        except BaseException as exc:          # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert not any(t.is_alive() for t in threads), "a racing thread hung"
    if errors:
        raise errors[0]
    return results


@pytest.fixture()
def widened(monkeypatch):
    """Sleep after every read of the holds: the gate's read and the line's
    write are where the race lived. The locked check reads them too, but
    under the lock, so it only gets slower there. And let ten checkouts in
    at once: the server's default of 8 concurrent executions would answer
    the ninth "busy" before it ever reached the shelf."""
    monkeypatch.setenv("DBBASIC_MAX_CONCURRENT_EXECUTIONS", "32")
    real = object_reservations.read_holds

    def slow(*args, **kwargs):
        held = real(*args, **kwargs)
        time.sleep(0.05)
        return held

    monkeypatch.setattr(object_reservations, "read_holds", slow)


def _baskets(box, n, product_id, quantity="1"):
    tokens = []
    for _ in range(n):
        status, cart = box.call("anon", "POST", "/objects/action_cart",
                                {"action": "add", "product_id": product_id,
                                 "quantity": quantity})
        assert status == 200
        tokens.append(cart["session_token"])
    return tokens


def _checkout(box, token):
    return box.call("anon", "POST", "/objects/action_checkout",
                    {"session_token": token, "customer_email": "r@example.test"})


@pytest.mark.parametrize("buyers", [2, 5, 10])
def test_racing_buyers_for_one_unit_exactly_one_gets_it(shop, widened, buyers):
    tokens = _baskets(shop, buyers, "mug")
    answers = race(buyers, lambda i: _checkout(shop, tokens[i]))

    statuses = [status for status, _ in answers]
    assert statuses.count(200) == 1, answers
    assert statuses.count(409) == buyers - 1, answers
    orders = _orders(shop)
    assert len(orders) == 1, f"{len(orders)} orders for one mug"
    lines = [line for line in _rows(shop, "order_lines")
             if line["order_id"] == orders[0]["id"]]
    assert len(lines) == 1
    # The losers left nothing behind: no orphan order, line or invoice, and
    # their baskets can be checked out again.
    assert len(_rows(shop, "order_lines")) == 1
    assert len(_rows(shop, "invoices")) == 1
    open_carts = [c for c in _rows(shop, "carts") if c.get("status") == "open"]
    assert len(open_carts) == buyers - 1
    assert not any(c.get("checkout_claim") for c in open_carts)
    assert _available(shop) == 0


@pytest.mark.parametrize("units,buyers", [(3, 8), (5, 10)])
def test_racing_buyers_for_n_units_n_get_one_and_stock_never_goes_negative(
        shop, widened, units, buyers):
    _stock_product(shop, "lamp", on_hand=units)
    tokens = _baskets(shop, buyers, "lamp")
    answers = race(buyers, lambda i: _checkout(shop, tokens[i]))

    assert [status for status, _ in answers].count(200) == units, answers
    assert len(_orders(shop)) == units
    assert _available(shop, "lamp") == 0

    # And when every one of them is paid and fulfilled, the shelf ends at
    # zero: the holds became the moves, one for one.
    for status, body in answers:
        if status == 200:
            _pay(shop, body)
    assert object_stock.total_quantity("lamp", base_dir=shop.data_dir) == 0
    assert _available(shop, "lamp") == 0


# --- what ends a hold ------------------------------------------------------------


def _pay(box, checkout_body):
    """Pay the order's invoice and run the shop's reaction to it -- the
    payment handler, in process, as the change dispatcher would."""
    import object_execution
    import python_object_runtime
    _setting_once(box, "shop.stock_location", "shelf")
    _setting_once(box, "shop.customer_location", "cust")
    payment = object_records.create_collection_record(
        "payments", {"invoice_id": checkout_body["invoice_id"],
                     "amount_cents": str(checkout_body["total_cents"]),
                     "status": "received", "method": "card",
                     "received_on": datetime.now().date().isoformat(),
                     "owner_id": "shop"},
        base_dir=box.data_dir)
    outcome = object_execution.execute_object(
        python_object_runtime.PythonObjectRuntime(),
        object_execution.ObjectExecutionRequest(
            "system_shop_fulfillment", method="EVENT",
            payload={"collection": "payments", "record_id": payment["id"]}))
    assert outcome.ok, outcome.error
    assert outcome.result.get("shipped") is True, outcome.result
    return outcome.result


def _setting_once(box, key, value):
    if not any(row.get("key") == key for row in _rows(box, "app_settings")):
        _put(box, "app_settings", key=key, value=value)


def test_paying_turns_the_hold_into_the_stock_move_without_counting_twice(shop):
    _stock_product(shop, "lamp", on_hand=2)
    status, first = _buy(shop, "lamp")
    assert status == 200
    assert _available(shop, "lamp") == 1

    _pay(shop, first)
    sale_moves = [m for m in _rows(shop, "stock_moves")
                  if m.get("product_id") == "lamp" and m.get("reason") == "sale"]
    assert len(sale_moves) == 1
    assert object_stock.total_quantity("lamp", base_dir=shop.data_dir) == 1
    # Not 0 (moved AND still held) and not 2 (released before it moved).
    assert _available(shop, "lamp") == 1
    assert _buy(shop, "lamp")[0] == 200
    assert _buy(shop, "lamp")[0] == 409


def test_cancelling_an_order_gives_its_goods_back(shop):
    status, first = _buy(shop)
    assert status == 200
    assert _buy(shop)[0] == 409
    # The order's owner (the shop) cancels it: the transition ladder asks
    # for the owner, not for an admin.
    shop.add_user("shop")
    status, body = shop.call("shop", "PUT",
                             f"/collections/orders/records/{first['order_id']}",
                             {"status": "cancelled"})
    assert status == 200, body
    assert _buy(shop)[0] == 200


def test_an_unpaid_online_order_lets_go_after_the_hold(shop):
    status, first = _buy(shop)
    assert status == 200
    _age(shop, first["order_id"], 29)
    assert _buy(shop)[0] == 409
    _age(shop, first["order_id"], 31)          # pickup.hold_minutes, default 30
    assert _buy(shop)[0] == 200


def test_a_paid_order_holds_however_old_until_its_goods_move(shop):
    _setting(shop, "shop.auto_fulfill", "false")
    status, first = _buy(shop)
    assert status == 200
    object_records.create_collection_record(
        "payments", {"invoice_id": first["invoice_id"], "amount_cents": "1000",
                     "status": "received", "method": "card",
                     "received_on": "2026-11-30", "owner_id": "shop"},
        base_dir=shop.data_dir)
    _age(shop, first["order_id"], 6000)
    assert _buy(shop)[0] == 409


# --- pay at pickup ----------------------------------------------------------------


def test_pay_at_pickup_holds_until_the_window_closes_plus_the_grace(shop):
    """The drive to the store: the shopper pays at the counter, so the age
    of their order means nothing; the window they were promised does."""
    _setting(shop, "pickup.pay_at_pickup", "true")
    _slot(shop, "s1", starts_in=120)
    status, first = _buy(shop, fulfillment_method="pickup", pickup_slot_id="s1",
                         pay_at_pickup=True)
    assert status == 200, first
    order = object_records.get_collection_record("orders", first["order_id"],
                                                 base_dir=shop.data_dir)
    assert order["pay_at_pickup"] == "true"
    assert first["held_until"].startswith(
        (datetime.now() + timedelta(minutes=120 + 15 + 30)).isoformat()[:13])

    _age(shop, first["order_id"], 600)          # long past the 30-minute hold
    assert _buy(shop)[0] == 409, "a pay-at-pickup order lost its goods by age"

    # The window has closed and the grace (default 30) has run out.
    past = datetime.now() - timedelta(minutes=50)
    object_records.update_collection_record(
        "pickup_slots", "s1", {"starts_at": (past - timedelta(minutes=15)).isoformat(),
                               "ends_at": past.isoformat()},
        base_dir=shop.data_dir)
    assert _buy(shop)[0] == 200


def test_pay_at_pickup_is_refused_where_the_shop_does_not_offer_it(shop):
    _slot(shop, "s1", starts_in=120)
    status, body = _buy(shop, fulfillment_method="pickup", pickup_slot_id="s1",
                        pay_at_pickup=True)
    assert status == 409 and "pickup.pay_at_pickup" in body["error"]
    _setting(shop, "pickup.pay_at_pickup", "true")
    status, body = _buy(shop, pay_at_pickup=True)
    assert status == 409 and "only for collection orders" in body["error"]
    assert _orders(shop) == []


def test_the_window_and_the_shelf_agree_on_whether_an_order_still_holds():
    """Pure: object_pickup.hold_lapsed is the one rule."""
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    paid = {"paid-inv"}
    online = {"status": "draft", "invoice_id": "i1", "created_at": "2026-11-30T11:00:00Z"}
    assert object_pickup.hold_lapsed(online, paid_invoice_ids=paid, now=now, minutes=30)
    assert not object_pickup.hold_lapsed(online, paid_invoice_ids=None, now=now, minutes=30)
    at_counter = {**online, "pay_at_pickup": "true", "notes": "[pickup_slots/s1]"}
    ends = {"s1": "2026-11-30T11:45:00+00:00"}
    assert not object_pickup.hold_lapsed(at_counter, paid_invoice_ids=paid, now=now,
                                         minutes=30, grace=30, slot_ends=ends)
    assert object_pickup.hold_lapsed(at_counter, paid_invoice_ids=paid, now=now,
                                     minutes=30, grace=10, slot_ends=ends)
    # No window to read: kept (fails closed).
    assert not object_pickup.hold_lapsed({**at_counter, "notes": ""},
                                         paid_invoice_ids=paid, now=now, minutes=30)
    assert object_pickup.hold_lapsed({"status": "cancelled"}, paid_invoice_ids=None,
                                     now=now, minutes=30)


def test_what_is_held_is_ordered_less_moved_for_live_reserving_orders():
    """Pure: the fold."""
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    fresh = "2026-11-30T11:59:00Z"
    orders = [
        {"id": "a", "status": "draft", "reserves_stock": "true", "created_at": fresh},
        {"id": "b", "status": "partial", "reserves_stock": "true"},
        {"id": "c", "status": "shipped", "reserves_stock": "true"},
        {"id": "d", "status": "confirmed"},                       # back office
        {"id": "e", "status": "confirmed", "reserves_stock": "true",
         "fulfillment_source": "dropship"},
        {"id": "f", "status": "cancelled", "reserves_stock": "true"},
    ]
    lines = [{"id": f"l{o['id']}", "order_id": o["id"], "product_id": "p",
              "quantity": "3"} for o in orders]
    moves = [{"reference": "shipments/s9:line/sl1 WEB-1"}]
    shipment_lines = [{"id": "sl1", "order_line_id": "lb", "quantity": "2"},
                      {"id": "sl2", "order_line_id": "lb", "quantity": "1"}]
    moved = object_reservations.moved_by_line(moves, shipment_lines)
    assert moved == {"lb": Decimal("2")}           # sl2 has not moved yet
    held = object_reservations.held_by_product(
        orders, lines, moved=moved, paid_invoice_ids=set(), now=now,
        minutes=30, grace=30)
    assert held == {"p": Decimal("4")}             # a: 3, b: 3 - 2


# --- backorders, other writers, the declaration ---------------------------------


def test_a_backorder_records_what_is_short_of_what_is_available(shop):
    """Backorder-allowed products still sell; what is recorded as owed is
    measured against what is AVAILABLE, not what is on the shelf."""
    _stock_product(shop, "kettle", on_hand=1, backorder_policy="allow")
    assert _buy(shop, "kettle")[0] == 200
    status, body = _buy(shop, "kettle", quantity="2")
    assert status == 200, body
    assert body["backordered"][0]["short_by"] == "2"
    owed = [row for row in _rows(shop, "backorders") if row["product_id"] == "kettle"]
    assert [row["quantity"] for row in owed] == ["2"]


def test_a_back_office_order_does_not_reserve_and_is_not_refused(shop):
    status, order = shop.call("admin", "POST", "/collections/orders/records",
                              {"doc_type": "sale", "number": "BO-1",
                               "customer_name": "Walk-in", "status": "confirmed",
                               "owner_id": "shop"})
    assert status == 201, order
    assert order["record"].get("reserves_stock") in ("false", "", None)
    status, line = shop.call("admin", "POST", "/collections/order_lines/records",
                             {"order_id": order["record"]["id"], "product_id": "mug",
                              "quantity": "5", "unit_price_cents": "1000", "description": "Mug",
                              "owner_id": "shop"})
    assert status == 201, line
    assert _buy(shop)[0] == 200


def test_the_hold_is_enforced_for_every_writer_of_an_order_line(shop):
    status, first = _buy(shop)
    assert status == 200
    status, body = shop.call("admin", "POST", "/collections/order_lines/records",
                             {"order_id": first["order_id"], "product_id": "mug",
                              "quantity": "1", "unit_price_cents": "1000", "description": "Mug",
                              "owner_id": "shop"})
    assert status == 409, body
    assert body["code"] == "check_refused" and body["check"] == "stock_hold"


def test_a_client_cannot_switch_an_orders_hold_off(shop):
    status, first = _buy(shop)
    status, body = shop.call("admin", "PUT",
                             f"/collections/orders/records/{first['order_id']}",
                             {"reserves_stock": "false"})
    assert status >= 400, body
    order = object_records.get_collection_record("orders", first["order_id"],
                                                 base_dir=shop.data_dir)
    assert order["reserves_stock"] == "true"


def test_order_lines_declare_the_stock_hold_and_its_reads():
    """AGENTS.md: a check is wired by the SCHEMA. And everything the verdict
    reads must be in `reads`, or a writer to it is not held still."""
    schema = json.loads((ROOT / "packages/app-orders/schemas/order_lines.json").read_text())
    (check,) = [c for c in schema["locked_checks"] if c["name"] == "stock_hold"]
    assert check["object"] == "system_stock_hold" and check["lock"] == "stock"
    assert {"orders", "products", "stock_moves", "locations", "shipment_lines",
            "payments", "invoices", "pickup_slots", "app_settings"} <= set(check["reads"])
    manifest = json.loads((ROOT / "packages/app-orders/dbbasic-package.json").read_text())
    assert "system_stock_hold" in {o["id"] for o in manifest["objects"]}
