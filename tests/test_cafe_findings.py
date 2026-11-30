"""Findings from a simulated café run, each checked through the real HTTP API.

A café is a shop whose customers sign in to order coffee, which makes every
customer a registered user and every public object a door anyone can push.
These tests call the app the way a customer would -- the ASGI app in this
process, permission enforcement ON, scripts/try_package.py's Sandbox -- because
the bugs they pin were all invisible to the in-process tests: those call an
object as server code, and the server code was trusting what only a request
could have said.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


def _soon(hours=3):
    return (datetime.now() + timedelta(hours=hours)).replace(microsecond=0)


@pytest.fixture()
def cafe():
    with Sandbox(["app-shop", "app-pickup", "app-promotions", "app-payments",
                  "app-settings"]) as box:
        box.add_user("alice")
        box.add_user("mallory")
        box.add_user("maria", roles=["manager"])
        status, _ = box.call("admin", "POST", "/collections/products/records",
                             {"id": "latte", "name": "Latte", "price_cents": "400",
                              "product_type": "service", "is_active": "true",
                              "owner_id": "shop"})
        assert status == 201
        start = _soon()
        status, _ = box.call("admin", "POST", "/collections/pickup_slots/records",
                             {"id": "slot1", "starts_at": start.isoformat(),
                              "ends_at": (start + timedelta(minutes=15)).isoformat(),
                              "capacity": "1", "orders_taken": "0",
                              "is_open": "true", "owner_id": "shop"})
        assert status == 201
        yield box


# -- 1. the slot board is shop configuration ----------------------------------

def test_a_customer_cannot_resize_close_or_add_a_pickup_slot(cafe):
    """One PUT from any signed-in customer raised a full window to 99 places.

    Slots are what a shop can physically hand over; a customer who can edit
    them can book a window the kitchen cannot serve, or post a window of
    their own onto the public picker."""
    status, _ = cafe.call("alice", "PUT", "/collections/pickup_slots/records/slot1",
                          {"capacity": "99"})
    assert status == 403
    status, _ = cafe.call("alice", "PUT", "/collections/pickup_slots/records/slot1",
                          {"orders_taken": "0", "is_open": "true"})
    assert status == 403
    status, _ = cafe.call("alice", "POST", "/collections/pickup_slots/records",
                          {"starts_at": _soon().isoformat(), "capacity": "5"})
    assert status == 403
    status, body = cafe.call("admin", "GET", "/collections/pickup_slots/records/slot1")
    assert body["record"]["capacity"] == "1"


def test_a_customer_still_reads_the_board_and_a_manager_runs_it(cafe):
    """Read stays open to signed-in users (storefront renders read it); the
    shift is run by role:manager, and still cannot delete a window."""
    status, body = cafe.call("alice", "GET", "/collections/pickup_slots/records/slot1")
    assert status == 200 and body["record"]["id"] == "slot1"
    status, body = cafe.call("maria", "PUT", "/collections/pickup_slots/records/slot1",
                             {"capacity": "3"})
    assert status == 200 and body["record"]["capacity"] == "3"
    status, body = cafe.call("maria", "POST", "/collections/pickup_slots/records",
                             {"starts_at": _soon(4).isoformat(), "capacity": "2"})
    assert status == 201
    status, _ = cafe.call("maria", "DELETE", "/collections/pickup_slots/records/slot1")
    assert status == 403


def test_a_manager_who_loses_the_role_cannot_edit_their_own_slot(cafe):
    """The owner fallback is off for update: a slot a manager created is the
    shop's, not theirs, once they no longer run the shift."""
    # Created by an admin on alice's behalf: a manager may not name another
    # owner on create (the owner_id rule refuses that without an on_behalf grant).
    status, body = cafe.call("admin", "POST", "/collections/pickup_slots/records",
                             {"starts_at": _soon(5).isoformat(), "capacity": "2",
                              "owner_id": "alice"})
    assert status == 201
    status, _ = cafe.call("alice", "PUT",
                          f"/collections/pickup_slots/records/{body['record']['id']}",
                          {"capacity": "50"})
    assert status == 403


def test_the_withdrawn_slot_grant_is_retracted_so_an_upgrade_removes_it():
    """A box installed before 0.1.3 holds the old registered create/read/update
    rule; only a `retracted` entry identical to it removes it there."""
    fragment = json.loads((ROOT / "packages/app-pickup/permissions/rules.json").read_text())
    retracted = [{k: v for k, v in rule.items() if k != "reason"}
                 for rule in fragment["retracted"]]
    assert {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update"],
            "collection": "pickup_slots"} in retracted
    for rule in fragment["rules"]:
        if rule.get("collection") == "pickup_slots" and rule["principal"] == "registered":
            assert rule["actions"] == ["read"]


# -- 2. nothing a shopper sends sets a price ----------------------------------

def _cart(box, **payload):
    """An anonymous shopper's basket call. The first add carries no token;
    the shop mints one and every later call sends it back."""
    body = {"action": "add", **payload}
    if getattr(box, "basket", ""):
        body["session_token"] = box.basket
    status, answer = box.call("anon", "POST", "/objects/action_cart", body)
    if isinstance(answer, dict) and answer.get("session_token"):
        box.basket = answer["session_token"]
    return status, answer


def _checkout(box, **payload):
    return box.call("anon", "POST", "/objects/action_checkout",
                    {"session_token": getattr(box, "basket", ""), **payload})


def _rows(box, collection):
    return object_records.read_collection_records(collection, base_dir=box.data_dir)


def _declare_oat_milk(box):
    status, _ = box.call("admin", "PUT", "/collections/products/records/latte",
                         {"modifiers": '{"Oat milk": 60, "No foam": 0}'})
    assert status == 200


def test_oat_milk_written_into_the_note_at_no_charge_is_refused(cafe):
    """The café run's order: a latte, note "oat milk", modifier_cents 0.
    The cook reads the note; the till read the 0."""
    _declare_oat_milk(cafe)
    status, body = _cart(cafe, product_id="latte", line_note="oat milk",
                         modifier_cents="0")
    assert status == 400 and "Oat milk" in body["error"]
    assert _rows(cafe, "cart_items") == []


def test_a_price_the_request_states_is_refused_unless_it_is_the_shops(cafe):
    """A delta for an extra nobody declared, or the wrong price for one
    that is declared, is a stranger pricing their own lunch."""
    status, _ = _cart(cafe, product_id="latte", modifier_cents="1",
                      line_note="extra shot")
    assert status == 400
    _declare_oat_milk(cafe)
    status, body = _cart(cafe, product_id="latte", modifiers=["Oat milk"],
                         modifier_cents="0")
    assert status == 400 and body["modifier_cents"] == 60
    status, body = _cart(cafe, product_id="latte", modifiers=["Soy milk"])
    assert status == 400 and "Oat milk" in body["error"]
    assert _rows(cafe, "cart_items") == []


def test_a_named_extra_is_priced_by_the_shop_and_charged_at_checkout(cafe):
    _declare_oat_milk(cafe)
    status, body = _cart(cafe, product_id="latte", modifiers="oat milk, no foam")
    assert status == 200, body
    line = body["lines"][0]
    assert (line["modifier_cents"], line["line_total_cents"]) == (60, 460)
    assert line["modifiers"] == ["Oat milk", "No foam"]
    status, body = _checkout(cafe, preview="true")
    assert status == 200 and body["total_cents"] == 460


def test_a_line_priced_by_its_client_before_the_fix_cannot_be_checked_out(cafe):
    """A basket line already in the store with a delta no declared extra
    explains is refused at checkout, not charged as it stands."""
    _cart(cafe, product_id="latte")
    item = _rows(cafe, "cart_items")[0]
    object_records.update_collection_record(
        "cart_items", item["id"], {"modifier_cents": "1"}, base_dir=cafe.data_dir)
    status, body = _checkout(cafe, customer_email="ada@example.test")
    assert status == 409 and body["inactive"][0]["cart_item_id"] == item["id"]
    assert _rows(cafe, "orders") == []


def test_a_changed_extra_price_is_shown_and_confirmed_like_a_unit_price(cafe):
    _declare_oat_milk(cafe)
    _cart(cafe, product_id="latte", modifiers=["Oat milk"])
    cafe.call("admin", "PUT", "/collections/products/records/latte",
              {"modifiers": '{"Oat milk": 75}'})
    status, body = _checkout(cafe, customer_email="ada@example.test")
    assert status == 409
    change = body["price_changes"][0]
    assert (change["kind"], change["was_cents"], change["now_cents"]) == ("modifier", 60, 75)
    status, body = _checkout(cafe, customer_email="ada@example.test",
                             confirm_prices="true")
    assert status == 200 and body["total_cents"] == 475


@pytest.mark.parametrize("quantity", ["0.001", "1.5", "Infinity", "NaN"])
def test_a_quantity_cannot_make_a_latte_cost_nothing(cafe, quantity):
    """0.001 of a 400c latte rounded to a 0c line and a free order."""
    status, body = _cart(cafe, product_id="latte", quantity=quantity)
    assert status == 400, body
    assert _rows(cafe, "cart_items") == []


def test_a_public_checkout_cannot_choose_the_date_a_promotion_is_judged_on(cafe):
    """`today` from the request redeemed a code that ended in 2020."""
    status, _ = cafe.call("admin", "POST", "/collections/promotions/records",
                          {"code": "SUMMER", "kind": "percent", "value": "50",
                           "is_active": "true", "starts_on": "2020-06-01",
                           "ends_on": "2020-08-31", "owner_id": "shop"})
    assert status == 201
    _cart(cafe, product_id="latte")
    status, body = _checkout(cafe, preview="true", promo_code="SUMMER",
                             today="2020-07-01")
    assert status == 409 and "ended" in body["error"]


def test_a_line_the_new_rules_would_refuse_can_still_be_taken_out(cafe):
    """Setting a line to nothing removes it, whatever its note says: a
    basket from before the fix must not trap a shopper's line."""
    _cart(cafe, product_id="latte", line_note="oat milk")
    _declare_oat_milk(cafe)
    item = _rows(cafe, "cart_items")[0]
    status, body = _cart(cafe, action="set", cart_item_id=item["id"], quantity="0")
    assert status == 200 and body["lines"] == []


def test_the_extras_and_the_note_must_fit_the_order_line(cafe):
    """They travel to order_lines.line_note together (300 characters), so
    an overlong pair is refused in the basket, not half-way through the
    order."""
    _declare_oat_milk(cafe)
    status, body = _cart(cafe, product_id="latte", modifiers=["Oat milk"],
                         line_note="x" * 295)
    assert status == 400 and "300" in body["error"]


def test_a_mistyped_extras_list_declares_nothing_rather_than_something():
    """Bad JSON, a negative, a fraction or a boolean price sell no extra;
    they never sell one at a price nobody set."""
    import object_cart
    assert object_cart.declared_modifiers({"modifiers": "{oat"}) == {}
    assert object_cart.declared_modifiers({"modifiers": '["Oat milk"]'}) == {}
    assert object_cart.declared_modifiers(
        {"modifiers": '{"A": -5, "B": 0.5, "C": true, "": 9, "D": "70"}'}) == {"D": 70}
    assert object_cart.note_names_a_priced_extra(
        "no oat milk", {"modifiers": '{"Oat milk": 60}'}, []) == ""
    assert object_cart.note_names_a_priced_extra(
        "extra hot; + oat milk", {"modifiers": '{"Oat milk": 60}'}, []) == "Oat milk"


# -- 3. the shop mints the basket token ---------------------------------------

def test_a_client_chosen_basket_token_is_refused_and_the_shop_mints_one(cafe):
    """A basket opened on whatever token the request named, so the token
    was whatever the client chose -- "a" included."""
    for chosen in ("a", "my-chosen-token"):
        status, body = cafe.call("anon", "POST", "/objects/action_cart",
                                 {"session_token": chosen, "action": "add",
                                  "product_id": "latte"})
        assert status == 400 and body["code"] == "unknown_session_token"
    long_but_chosen = "x" * 40
    status, body = cafe.call("anon", "POST", "/objects/action_cart",
                             {"session_token": long_but_chosen, "action": "add",
                              "product_id": "latte"})
    assert status == 404 and body["code"] == "unknown_session_token"
    assert _rows(cafe, "carts") == []

    status, body = cafe.call("anon", "POST", "/objects/action_cart",
                             {"action": "add", "product_id": "latte"})
    assert status == 200
    minted = body["session_token"]
    assert len(minted) >= 32
    status, body = cafe.call("anon", "POST", "/objects/action_cart",
                             {"session_token": minted, "action": "add",
                              "product_id": "latte"})
    assert status == 200 and body["lines"][0]["quantity"] == "2"


def test_another_caller_cannot_read_a_basket_by_guessing_its_token(cafe):
    _cart(cafe, product_id="latte")
    status, body = cafe.call("mallory", "POST", "/objects/action_cart",
                             {"session_token": "my-chosen-token", "action": "get"})
    assert status == 400
    status, body = cafe.call("mallory", "POST", "/objects/action_cart",
                             {"session_token": "y" * 32, "action": "get"})
    assert status == 200 and body["lines"] == [] and body["cart_id"] == ""
    status, body = cafe.call("mallory", "POST", "/objects/action_cart",
                             {"action": "get"})
    assert status == 200 and body["lines"] == [] and body["session_token"] == ""


def test_a_short_token_no_longer_reaches_its_checked_out_order(cafe):
    """A basket opened on "a" before the fix and checked out answered a
    repeat checkout on "a" with its order's pay and tracking links."""
    object_records.create_collection_record(
        "carts", {"id": "old", "session_token": "a", "status": "open",
                  "owner_id": "shop"}, base_dir=cafe.data_dir)
    object_records.create_collection_record(
        "cart_items", {"id": "old-1", "cart_id": "old", "product_id": "latte",
                       "description": "Latte", "quantity": "1",
                       "unit_price_cents": "400", "owner_id": "shop"},
        base_dir=cafe.data_dir)
    status, body = cafe.call("anon", "POST", "/objects/action_checkout",
                             {"session_token": "a",
                              "customer_email": "ada@example.test"})
    assert status == 404 and "pay_path" not in body
    assert _rows(cafe, "orders") == []


def test_the_shop_page_takes_its_token_from_the_cart_not_from_the_visitor(cafe):
    """site_shop passed a cookie or form token straight through. It now
    forwards _identity, so action_cart mints, and the page sets the cookie
    from what it was handed."""
    chosen = "z" * 30
    status, body = cafe.call("anon", "POST", "/objects/site_shop",
                             {"do": "add", "product_id": "latte",
                              "session_token": chosen})
    assert status == 200, body
    tokens = {row["session_token"] for row in _rows(cafe, "carts")}
    assert chosen not in tokens and len(tokens) == 1
    assert len(next(iter(tokens))) >= 32


# -- 4. an unpaid booking's hold lapses -----------------------------------------

def _book_slot1(box, email):
    box.basket = ""
    _cart(box, product_id="latte")
    return _checkout(box, customer_email=email, fulfillment_method="pickup",
                     pickup_slot_id="slot1")


def _age(box, order_id, minutes):
    """Pretend the order was raised `minutes` ago (created_at is the record
    store's own stamp, UTC with a Z)."""
    from datetime import timezone
    raised = (datetime.now(timezone.utc) - timedelta(minutes=minutes))
    object_records.update_collection_record(
        "orders", order_id,
        {"created_at": raised.isoformat().replace("+00:00", "Z")},
        base_dir=box.data_dir, preserve_read_only=True)


def _picker_has_slot1(box):
    status, body = box.call("anon", "POST", "/objects/action_pickup_slots", {})
    assert status == 200
    return any(slot["id"] == "slot1" for slot in body["slots"])


def test_an_unpaid_checkout_stops_holding_its_window_after_the_hold(cafe):
    """One unpaid order filled a one-place 6pm for good: the window refused
    every later shopper and dropped off the picker."""
    status, first = _book_slot1(cafe, "ghost@example.test")
    assert status == 200, first
    status, body = _book_slot1(cafe, "late@example.test")
    assert status == 409 and "full" in body["error"]
    assert not _picker_has_slot1(cafe)

    _age(cafe, first["order_id"], 31)          # default hold: 30 minutes
    assert _picker_has_slot1(cafe)
    status, body = _book_slot1(cafe, "late@example.test")
    assert status == 200, body


def test_a_paid_booking_keeps_its_place_however_old(cafe):
    status, first = _book_slot1(cafe, "paid@example.test")
    assert status == 200
    object_records.create_collection_record(
        "payments", {"id": "pay-1", "invoice_id": first["invoice_id"],
                     "amount_cents": "400", "status": "received",
                     "method": "card", "received_on": "2026-11-30",
                     "owner_id": "shop"},
        base_dir=cafe.data_dir)
    _age(cafe, first["order_id"], 600)
    assert not _picker_has_slot1(cafe)
    status, body = _book_slot1(cafe, "late@example.test")
    assert status == 409


def test_the_hold_is_a_setting_and_zero_keeps_every_hold(cafe):
    status, first = _book_slot1(cafe, "ghost@example.test")
    assert status == 200
    status, setting = cafe.call("admin", "POST", "/collections/app_settings/records",
                                {"key": "pickup.hold_minutes", "value": "0"})
    assert status == 201, setting
    _age(cafe, first["order_id"], 600)
    assert not _picker_has_slot1(cafe)          # 0: holds never lapse
    status, _ = cafe.call("admin", "PUT", "/collections/app_settings/records/"
                          + setting["record"]["id"], {"value": "120"})
    assert status == 200
    _age(cafe, first["order_id"], 60)
    assert not _picker_has_slot1(cafe)          # inside a two-hour hold
    _age(cafe, first["order_id"], 121)
    assert _picker_has_slot1(cafe)


def test_a_public_caller_cannot_move_the_clock_the_slots_are_judged_by(cafe):
    """`now` from the request decided "too soon" and "already passed"."""
    status, body = cafe.call("anon", "POST", "/objects/action_pickup_slots",
                             {"now": "2000-01-01T00:00:00"})
    assert status == 200 and not body["now"].startswith("2000")


def test_which_bookings_lapse_is_decided_from_evidence_and_fails_closed():
    """Pure: cancelled always lapses; an unpaid draft lapses only past the
    hold; unreadable payments lapse nothing; "Z" and "+00:00" are one
    instant."""
    import object_pickup
    from datetime import timezone
    now = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    orders = [
        {"status": "draft", "invoice_id": "i1", "notes": "Web [pickup_slots/s1]",
         "created_at": "2026-11-30T11:00:00Z"},                   # old, unpaid
        {"status": "draft", "invoice_id": "i2", "notes": "[pickup_slots/s1]",
         "created_at": "2026-11-30T11:50:00+00:00"},              # inside hold
        {"status": "draft", "invoice_id": "i3", "notes": "[pickup_slots/s1]",
         "created_at": "2026-11-30T09:00:00Z"},                   # old, paid
        {"status": "cancelled", "notes": "[pickup_slots/s2]"},
        {"status": "confirmed", "notes": "[pickup_slots/s2]",
         "created_at": "2026-01-01T00:00:00Z"},
        {"status": "draft", "invoice_id": "i4", "notes": "[pickup_slots/s1]"},  # no age
    ]
    paid = object_pickup.paid_invoice_ids(
        [], [{"invoice_id": "i3", "status": "received"},
             {"invoice_id": "i1", "status": "bounced"}])
    assert object_pickup.lapsed_holds(orders, paid_invoice_ids=paid, now=now,
                                      minutes=30) == {"s1": 1, "s2": 1}
    assert object_pickup.lapsed_holds(orders, paid_invoice_ids=None, now=now,
                                      minutes=30) == {"s2": 1}
    assert object_pickup.lapsed_holds(orders, paid_invoice_ids=paid, now=now,
                                      minutes=0) == {"s2": 1}
    assert object_pickup.orders_holding({"id": "s1", "orders_taken": "3"},
                                        {"s1": 1}) == 2
    assert object_pickup.hold_minutes("") == 30
