"""A gate sums the evidence, whatever require rule the caller is held to.

The second closing check of the require work (2026-12-06, HIGH-1) found that
fencing the rows a gate sums lets money and goods out twice. A require rule
that hides a sibling dispute's credit from a manager made the credit ceiling
3,600 where it was 600; one that hides a refund made the "already refunded"
check read "not yet"; one that hides a shipment made the whole order owed
again; one that hides a payment lapsed a paid booking's hold and sold its
place twice. AGENTS.md: "A gate must sum the evidence".

So a read that feeds a ceiling, a limit, an "already done" check, a capacity,
a number allocation or a balance reads every row, and when a require rule
hides any relevant row from the caller the action refuses
(object_access.EvidenceFencedError: 403, nothing written) rather than decide
on part of it. tests/test_object_access_guard.py holds every such read to the
pattern mechanically (rule 5 and GATE_FUNCTIONS).
"""

from __future__ import annotations

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_access
import object_execution
import object_permission_store
import object_records
from scripts.try_package import Sandbox

import test_disputes as td
import test_dispute_manager_access as dma

ROOT = Path(__file__).resolve().parents[1]
MANAGER = dma.MANAGER


@pytest.fixture()
def enforced(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")


def _require(data_dir, principal, collection, row_filter, actions=("read",)):
    policy = object_permission_store.read_stored_payload(data_dir)
    policy["rules"].append({"effect": "require", "principal": principal,
                            "actions": list(actions), "collection": collection,
                            "row_filter": row_filter, "reason": "fenced in review"})
    object_permission_store.replace_policy(policy, data_dir)


def _resolve(root, identity, **payload):
    payload.setdefault("dispute_id", "dis-1")
    payload["_identity"] = identity
    return object_execution.execute_object(
        td.RUNTIME, object_execution.ObjectExecutionRequest(
            "action_resolve_dispute", method="POST", payload=payload),
        roots=[root])


def _refused_as_fenced(outcome):
    assert not outcome.ok, outcome.result
    assert "EvidenceFencedError" in (outcome.error.type + outcome.error.message), outcome.error


# --- resolve_dispute: the credit ceiling (probe_ceiling) ------------------------------

def _credit_ceiling_module():
    spec = importlib.util.spec_from_file_location(
        "rd_probe", ROOT / "packages/app-disputes/objects/action/resolve_dispute.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_sibling_disputes_hidden_credit_refuses_the_ceiling_not_raises_it(
        tmp_path, monkeypatch, enforced):
    """probe_ceiling: paid 3,600, another dispute already credited 3,000. A
    read-own require on wallet_entries hid that credit from manager B, and
    the ceiling read 3,600 where it is 600."""
    data_dir, root = dma.shop(tmp_path, monkeypatch)
    td.dispute(data_dir, "dis-2", owner_id="carl", opened_by="carl", summary="Mug chipped")
    first = _resolve(root, MANAGER, dispute_id="dis-2", resolution_kind="credit",
                     amount_cents="3000")
    assert first.ok and first.result["ok"] is True, first
    rd = _credit_ceiling_module()
    dispute = object_records.get_collection_record("disputes", "dis-1", base_dir=data_dir)
    payments = object_records.read_collection_records("payments", base_dir=data_dir)
    access = object_access.Access(MANAGER, base_dir=data_dir)
    assert rd._credit_ceiling(data_dir, dispute, {"total_cents": "3600"}, payments,
                              access=access)[0] == 600

    _require(data_dir, "role:manager", "wallet_entries", {"owner_id": "$user_id"})
    access = object_access.Access(MANAGER, base_dir=data_dir)
    with pytest.raises(object_access.EvidenceFencedError):
        rd._credit_ceiling(data_dir, dispute, {"total_cents": "3600"}, payments, access=access)

    second = _resolve(root, MANAGER, resolution_kind="credit", amount_cents="3600")
    _refused_as_fenced(second)
    assert len(td.entries(data_dir)) == 1, "no second credit"
    assert dma.status(data_dir) == "open"
    claim = object_records.get_collection_record("disputes", "dis-1", base_dir=data_dir)
    assert claim["resolution_claim"] == "", "the claim is released"


def test_without_the_require_the_same_credit_is_held_to_the_ceiling(
        tmp_path, monkeypatch, enforced):
    data_dir, root = dma.shop(tmp_path, monkeypatch)
    td.dispute(data_dir, "dis-2", owner_id="carl", opened_by="carl", summary="Mug chipped")
    assert _resolve(root, MANAGER, dispute_id="dis-2", resolution_kind="credit",
                    amount_cents="3000").result["ok"] is True
    refused = _resolve(root, MANAGER, resolution_kind="credit", amount_cents="3600").result
    assert refused["status"] == 409 and refused["ceiling_cents"] == "600", refused


# --- resolve_dispute: a refund retried by a fenced manager -----------------------------

def test_a_refund_retry_by_a_fenced_manager_refuses_rather_than_refunding_twice(
        tmp_path, monkeypatch, enforced):
    """The refund landed and the request died before the dispute closed. A
    retry asks _already_refunded; a require that hides the refund from the
    manager read it as "not yet", and hook_refunds' ceiling (paid 3,600) let
    a second 1,000 through."""
    data_dir, root = dma.shop(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "refunds", {"id": "ref-1", "payment_id": "pay-1", "invoice_id": "inv-1",
                    "amount_cents": "1000",
                    "reason": "disputes/dis-1 crash before close", "refunded_on": "2026-07-03",
                    "owner_id": "shop"}, base_dir=data_dir)
    _require(data_dir, "role:manager", "refunds", {"owner_id": "$user_id"})
    retry = _resolve(root, MANAGER, resolution_kind="refund", amount_cents="1000")
    _refused_as_fenced(retry)
    assert [row["id"] for row in td.refunds(data_dir)] == ["ref-1"], "refunded once"
    assert dma.status(data_dir) == "open"


def test_an_unfenced_refund_retry_finds_the_refund_and_closes(tmp_path, monkeypatch, enforced):
    data_dir, root = dma.shop(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "refunds", {"id": "ref-1", "payment_id": "pay-1", "invoice_id": "inv-1",
                    "amount_cents": "1000",
                    "reason": "disputes/dis-1 crash before close", "refunded_on": "2026-07-03",
                    "owner_id": "shop"}, base_dir=data_dir)
    retry = _resolve(root, MANAGER, resolution_kind="refund", amount_cents="1000").result
    assert retry["ok"] is True and retry["refund_id"] == "ref-1", retry
    assert len(td.refunds(data_dir)) == 1


# --- create_shipment: the order shipped once --------------------------------------------

@pytest.fixture()
def warehouse():
    with Sandbox(["app-shipping"]) as box:
        box.add_user("pat", roles=["manager"])
        for collection, row in (
                ("orders", {"id": "o1", "doc_type": "sale", "number": "SO-1", "status": "draft",
                            "customer_name": "Ada", "owner_id": "pat"}),
                ("order_lines", {"id": "l1", "order_id": "o1", "description": "Mug",
                                 "quantity": "2", "unit_price_cents": "100",
                                 "line_total_cents": "200", "owner_id": "pat"})):
            object_records.create_collection_record(collection, row, base_dir=box.data_dir)
        object_records.update_collection_record("orders", "o1", {"status": "confirmed"},
                                                base_dir=box.data_dir, actor="test")
        yield box


def _ship(box):
    return box.call("pat", "POST", "/objects/action_create_shipment", {"order_id": "o1"})


def test_a_shipment_hidden_by_a_require_refuses_a_second_box(warehouse):
    status, first = _ship(warehouse)
    assert status == 200 and first.get("ok"), first
    rows = object_records.read_collection_records("shipment_lines", base_dir=warehouse.data_dir)
    assert len(rows) == 1
    for collection in ("shipments", "shipment_lines"):
        for row in object_records.read_collection_records(collection, base_dir=warehouse.data_dir):
            object_records.update_collection_record(collection, row["id"], {"owner_id": "other"},
                                                    base_dir=warehouse.data_dir, actor="test",
                                                    preserve_read_only=True)
    _require(warehouse.data_dir, "role:manager", "shipment_lines", {"owner_id": "$user_id"})
    status, second = _ship(warehouse)
    assert status == 403, (status, second)
    assert len(object_records.read_collection_records(
        "shipment_lines", base_dir=warehouse.data_dir)) == 1, "the order went into one box"


def test_without_the_require_a_shipped_order_has_nothing_left_to_ship(warehouse):
    status, first = _ship(warehouse)
    assert status == 200
    status, second = _ship(warehouse)
    assert status == 200 and second["lines"] == 0, (status, second)
    assert len(object_records.read_collection_records(
        "shipment_lines", base_dir=warehouse.data_dir)) == 1


# --- checkout: a paid booking's place is not sold twice ---------------------------------

def _soon(hours=3):
    return (datetime.now() + timedelta(hours=hours)).replace(microsecond=0)


@pytest.fixture()
def cafe():
    with Sandbox(["app-shop", "app-pickup", "app-promotions", "app-payments",
                  "app-settings"]) as box:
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


def _book(box, email, who="anon"):
    status, answer = box.call(who, "POST", "/objects/action_cart",
                              {"action": "add", "product_id": "latte"})
    assert status == 200, answer
    return box.call(who, "POST", "/objects/action_checkout",
                    {"session_token": answer["session_token"], "customer_email": email,
                     "fulfillment_method": "pickup", "pickup_slot_id": "slot1"})


def _paid_and_old(box, first):
    object_records.create_collection_record(
        "payments", {"id": "pay-1", "invoice_id": first["invoice_id"], "amount_cents": "400",
                     "status": "received", "method": "card", "received_on": "2026-11-30",
                     "owner_id": "shop"}, base_dir=box.data_dir)
    raised = datetime.now(timezone.utc) - timedelta(minutes=600)
    object_records.update_collection_record(
        "orders", first["order_id"], {"created_at": raised.isoformat().replace("+00:00", "Z")},
        base_dir=box.data_dir, preserve_read_only=True)


def test_a_payment_hidden_by_a_require_does_not_free_a_paid_place(cafe):
    """Overbooking: a require that hides payments from the shopper made the
    paid booking look unpaid, its hold lapsed, and the one-place window was
    sold again. A window's places are a SHARED count (third closing check):
    the hidden payment is counted, and the shopper gets the same "full" as
    without the rule, not a refusal."""
    status, first = _book(cafe, "paid@example.test")
    assert status == 200, first
    _paid_and_old(cafe, first)
    _require(cafe.data_dir, "public", "payments", {"owner_id": "$user_id"})
    status, second = _book(cafe, "late@example.test")
    assert status == 409 and "full" in second["error"], (status, second)
    orders = object_records.read_collection_records("orders", base_dir=cafe.data_dir)
    assert len(orders) == 1, "the window was not sold twice"


def test_without_the_require_the_paid_place_stays_taken(cafe):
    status, first = _book(cafe, "paid@example.test")
    assert status == 200
    _paid_and_old(cafe, first)
    status, second = _book(cafe, "late@example.test")
    assert status == 409, (status, second)
    assert len(object_records.read_collection_records("orders", base_dir=cafe.data_dir)) == 1


# --- shared counts: a yes/no about a shared resource never refuses ---------------------
#
# Third closing check (2026-12-06, MED, decided): a promotion's use cap and a
# pickup window's places are counted over every row, and an "own rows"
# require on those rows must neither shrink the count (handing the resource
# out twice) nor refuse (closing it to every shopper). The answer is the one
# a box without the rule gives, and it carries nothing of the hidden rows.

@pytest.fixture()
def promo_shop():
    with Sandbox(["app-promotions", "app-shop"]) as box:
        box.add_user("ann")
        box.add_user("bob")
        object_records.create_collection_record(
            "promotions", {"id": "promo-spring", "code": "SPRING", "kind": "percent",
                           "value": "1000", "max_redemptions": "2", "is_active": "true",
                           "owner_id": "shop"}, base_dir=box.data_dir)
        yield box


def _redeemed_by(box, user, n):
    for index in range(n):
        object_records.create_collection_record(
            "promotion_redemptions", {"id": f"red-{user}-{index}", "promotion_id": "promo-spring",
                                      "code_used": "SPRING", "customer_email": f"{user}@example.test",
                                      "owner_id": user}, base_dir=box.data_dir)


def _quote(box, who):
    return box.call(who, "POST", "/objects/action_check_promotion",
                    {"code": "SPRING", "subtotal_cents": "2000",
                     "customer_email": f"{who or 'guest'}@example.test"})


@pytest.mark.parametrize("principal, who", [("registered", "bob"), ("public", None)])
def test_another_customers_hidden_redemption_still_counts_and_never_refuses(
        promo_shop, principal, who):
    """The repro: Ann redeemed SPRING once; an own-rows require hides that
    from Bob (or a guest). Bob's quote answers as without the rule."""
    _redeemed_by(promo_shop, "ann", 1)
    without = _quote(promo_shop, who)
    assert without[0] == 200 and without[1]["applies"] is True, without
    _require(promo_shop.data_dir, principal, "promotion_redemptions", {"owner_id": "$user_id"})
    assert _quote(promo_shop, who) == without


@pytest.mark.parametrize("principal, who", [("registered", "bob"), ("public", None)])
def test_a_cap_reached_by_hidden_redemptions_is_still_reached(promo_shop, principal, who):
    _redeemed_by(promo_shop, "ann", 2)
    without = _quote(promo_shop, who)
    assert without[0] == 409, without
    _require(promo_shop.data_dir, principal, "promotion_redemptions", {"owner_id": "$user_id"})
    fenced = _quote(promo_shop, who)
    assert fenced == without, "the same answer: counted, not refused and not shrunk"
    body = json.dumps(fenced[1])
    assert "red-ann" not in body and "ann@example.test" not in body, "nothing of Ann's rows"


@pytest.mark.parametrize("principal", ["registered", "public"])
def test_a_booking_hidden_by_a_require_still_fills_the_window_without_refusing(cafe, principal):
    """Ann's booking fills the one-place window; a rule hides it (and its
    bill) from the next shopper: a signed-in Bob under a registered rule, a
    guest under a public one."""
    cafe.add_user("ann")
    cafe.add_user("bob")
    who = "bob" if principal == "registered" else "anon"
    status, first = _book(cafe, "ann@example.test", who="ann")
    assert status == 200, first
    slots_without = cafe.call(who, "POST", "/objects/action_pickup_slots", {})
    full_without = _book(cafe, "late@example.test", who=who)
    assert full_without[0] == 409 and "full" in full_without[1]["error"], full_without
    _require(cafe.data_dir, principal, "orders", {"owner_id": "$user_id"})
    _require(cafe.data_dir, principal, "invoices", {"owner_id": "$user_id"})
    slots_with = cafe.call(who, "POST", "/objects/action_pickup_slots", {})
    assert slots_with[0] == 200, slots_with
    assert [s["id"] for s in slots_with[1]["slots"]] == [s["id"] for s in slots_without[1]["slots"]]
    assert first["order_id"] not in json.dumps(slots_with[1])
    full_with = _book(cafe, "later@example.test", who=who)
    assert full_with[0] == 409 and "full" in full_with[1]["error"], full_with
    assert len(object_records.read_collection_records("orders", base_dir=cafe.data_dir)) == 1
