"""The commerce-action races of 2026-11-28, raced for real.

tests/test_findings_actions.py reproduces each race deterministically by
running the second request INSIDE a patched write of the first. That pins
the interleaving the fix has to survive, but it is one interleaving. Here
the same actions are run from several threads released together by a
barrier, against one data directory, repeated a few rounds; where the
natural window is too narrow to hit reliably, it is widened with a short
sleep at the exact point the old code was exposed (between its read and its
write), which is called out where it is done. Every test here was run
against the unfixed action and failed.

NO NETWORK. The Stripe-shaped calls are stubbed, and an autouse fixture
replaces socket.connect and urllib's opener so that anything that tried to
leave the machine fails the test instead of reaching a provider.
"""

from __future__ import annotations

import socket
import threading
import time
import urllib.request

import pytest

import object_execution
import object_records
import object_stripe
import test_findings_actions as tfa
import test_findings_money_gates as tmg

ROUNDS = 3


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a test in this file tried to reach the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", refuse)


def race(n, fn):
    """Run fn(i) on n threads released together; return results by index.
    An exception in a thread is re-raised here, not lost."""
    barrier = threading.Barrier(n)
    results = [None] * n
    errors = []

    def worker(i):
        try:
            barrier.wait(timeout=10)
            results[i] = fn(i)
        except BaseException as exc:          # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a racing thread hung"
    if errors:
        raise errors[0]
    return results


def widen(monkeypatch, collection, seconds=0.05, fn_name="read_collection_records"):
    """Sleep after every read of `collection`: the gap between a writer's
    read and its write is where these races lived."""
    real = getattr(object_records, fn_name)

    def slow(coll, *args, **kwargs):
        rows = real(coll, *args, **kwargs)
        if coll == collection:
            time.sleep(seconds)
        return rows

    monkeypatch.setattr(object_records, fn_name, slow)


# --- checkout -------------------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_submits_of_one_cart_raise_exactly_one_order(tmp_path, monkeypatch, round_):
    data_dir, root = tfa.shop(tmp_path, monkeypatch)
    tfa.add_to_cart(root, "tok-1", "2")
    widen(monkeypatch, "cart_items")      # between reading the open cart and writing

    results = race(4, lambda i: tfa.checkout(root, "tok-1"))

    assert all(r and r.get("ok") for r in results), results
    orders = tfa.rows(data_dir, "orders")
    assert len(orders) == 1, f"{len(orders)} orders for one cart"
    assert len(tfa.rows(data_dir, "invoices")) == 1
    assert {r["order_id"] for r in results} == {orders[0]["id"]}
    assert sum(1 for r in results if not r.get("duplicate")) == 1


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_orders_on_one_pickup_slot_are_all_counted(tmp_path, monkeypatch, round_):
    from datetime import datetime, timedelta
    now = datetime(2026, 7, 27, 12, 0, 0)
    data_dir, root = tfa.shop(tmp_path, monkeypatch)
    tfa.make(data_dir, "pickup_slots", id="s1",
             starts_at=(now + timedelta(minutes=60)).isoformat(),
             ends_at=(now + timedelta(minutes=75)).isoformat(),
             capacity=10, orders_taken=0, is_open="true", location_id="", owner_id="")
    n = 4
    for i in range(n):
        tfa.add_to_cart(root, f"tok-{i}")
    args = dict(fulfillment_method="pickup", pickup_slot_id="s1", now=now.isoformat())
    # Between reading orders_taken and writing it back.
    real_get = object_records.get_collection_record

    def slow_get(collection, *a, **k):
        row = real_get(collection, *a, **k)
        if collection == "pickup_slots":
            time.sleep(0.03)
        return row

    monkeypatch.setattr(object_records, "get_collection_record", slow_get)

    results = race(n, lambda i: tfa.checkout(root, f"tok-{i}", **args))

    assert all(r and r.get("ok") and not r.get("pickup_slot_error") for r in results), results
    assert len(tfa.rows(data_dir, "orders")) == n
    taken = tfa.rows(data_dir, "pickup_slots")[0]["orders_taken"]
    assert taken == str(n), f"{n} orders hold the slot but orders_taken={taken}"


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_checkouts_cannot_overspend_one_gift_card(tmp_path, monkeypatch, round_):
    data_dir, root = tfa.gift_card_shop(tmp_path, monkeypatch, balance=1000)
    tfa.add_to_cart(root, "tok-c")
    widen(monkeypatch, "wallet_entries", 0.03)

    tokens = ["tok-a", "tok-b", "tok-c"]
    results = race(3, lambda i: tfa.checkout(root, tokens[i], gift_card_code="GC-TEST"))

    applied = sum(int(r.get("gift_card_applied_cents") or 0) for r in results if r)
    assert tfa.balance(data_dir) >= 0, f"card balance is {tfa.balance(data_dir)}"
    assert applied == 1000 - tfa.balance(data_dir) <= 1000, (applied, results)
    # Whatever the card did not pay is still owed, on every order.
    for r in results:
        if r and r.get("ok"):
            assert r["amount_due_cents"] == r["total_cents"] - r["credit_applied_cents"]
            assert r["credit_applied_cents"] == r["gift_card_applied_cents"]


# --- wallet writers -------------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_auto_topup_passes_credit_one_charge_once(tmp_path, monkeypatch, round_):
    from datetime import datetime, timezone
    data = tmg.wallet_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_STRIPE_SECRET_KEY", "sk_test_stub")
    monkeypatch.setenv("DBBASIC_STRIPE_WEBHOOK_SECRET", "whsec_test_stub")
    object_records.create_collection_record("wallets", {
        "id": "w1", "owner_id": "dan", "is_active": "true",
        "auto_replenish_enabled": "true", "auto_replenish_threshold_minor": "1000",
        "auto_replenish_amount_minor": "500", "auto_replenish_monthly_cap_minor": "10000",
        "stripe_customer_id": "cus_1", "payment_method_ref": "pm_1"}, base_dir=data)
    today = datetime.now(timezone.utc).strftime("%Y-%m") + "-25"
    charges = {}
    lock = threading.Lock()

    def stripe(config, method, path, params=None, **kwargs):
        # Stripe's own idempotency: one intent per key. The sleep is the
        # provider round trip both passes wait through.
        time.sleep(0.05)
        with lock:
            return charges.setdefault(kwargs.get("idempotency_key"),
                                      {"id": f"pi_{len(charges) + 1}",
                                       "amount": params["amount"]})

    monkeypatch.setattr(object_stripe, "api_request", stripe)
    results = race(3, lambda i: tmg.run_object(
        "system_wallet_replenish", {"today": today}, "app-billing"))

    assert all(r.ok for r in results), [r.error for r in results]
    assert len(charges) == 1 and sum(c["amount"] for c in charges.values()) == 500
    credited = sum(int(row["amount_minor"]) for row in tmg.ledger(data, wallet_id="w1"))
    assert credited == 500, f"one 500 charge credited {credited}"


@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_deliveries_of_one_payment_open_one_gift_card(tmp_path, monkeypatch, round_):
    data = tmg.wallet_env(tmp_path, monkeypatch)

    def make(collection, record):
        return object_records.create_collection_record(collection, record, base_dir=data)

    make("products", {"id": "gc", "name": "Gift Card $50", "price_cents": "5000",
                      "is_gift_card": "true", "product_type": "digital", "owner_id": "shop"})
    make("invoices", {"id": "inv1", "number": "INV-1", "customer_name": "Ada",
                      "total_cents": "5000", "status": "sent", "owner_id": "shop"})
    make("orders", {"id": "o1", "number": "SO-1", "customer_name": "Ada",
                    "invoice_id": "inv1", "owner_id": "shop"})
    make("order_lines", {"id": "ol1", "order_id": "o1", "product_id": "gc",
                         "description": "Gift Card $50", "quantity": "1",
                         "unit_price_cents": "5000", "line_total_cents": "5000",
                         "owner_id": "shop"})
    payment = make("payments", {"id": "pay1", "invoice_id": "inv1", "amount_cents": "5000",
                                "method": "card", "received_on": "2026-07-24",
                                "status": "received", "owner_id": "shop"})
    event = {"event": "payments.record.created", "collection": "payments",
             "record_id": "pay1", "action": "create", "record": payment}
    widen(monkeypatch, "wallets", 0.05)   # between the marker look and the writes

    results = race(3, lambda i: tmg.run_object(
        "system_gift_card_issue", dict(event), "app-billing", method="EVENT"))

    assert all(r.ok for r in results), [r.error for r in results]
    cards = [w for w in object_records.read_collection_records("wallets", base_dir=data)
             if w.get("kind") == "gift_card"]
    credit = sum(int(e["amount_minor"]) for e in tmg.ledger(data))
    assert len(cards) == 1 and credit == 5000, (
        f"{len(cards)} gift cards and {credit} of credit for one 5000 sale")
    assert sum(r.result.get("issued", 0) for r in results) == 1


# --- buy_label with a PAID carrier (stub connector, no network) -----------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_clicks_buy_one_paid_label(tmp_path, monkeypatch, round_):
    import test_tracking as ttr
    data_dir, root, purchases = tfa.paid_carrier_shop(tmp_path, monkeypatch)
    # Between reading the shipment (no label yet) and calling the carrier.
    real_get = object_records.get_collection_record

    def slow_get(collection, *a, **k):
        row = real_get(collection, *a, **k)
        if collection == "shipments":
            time.sleep(0.05)
        return row

    monkeypatch.setattr(object_records, "get_collection_record", slow_get)

    results = race(4, lambda i: ttr.buy_label(root, shipment_id="shp-1"))

    assert purchases() == 1, f"{purchases()} paid labels bought for one shipment"
    assert sum(1 for r in results if r.get("ok")) == 1, results
    assert all(r.get("ok") or r.get("status") == 409 for r in results), results
    assert ttr.read(data_dir)["tracking_number"] == "PAID-1"


# --- resolve_dispute ------------------------------------------------------------

@pytest.mark.parametrize("kind", ["refund", "credit"])
@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_resolutions_of_one_dispute_compensate_once(
        tmp_path, monkeypatch, round_, kind):
    import test_disputes as td
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    # Between the "already compensated?" look and the write.
    widen(monkeypatch, "refunds" if kind == "refund" else "wallet_entries", 0.03)

    results = race(4, lambda i: td.resolve(root, dispute_id="dis-1",
                                           resolution_kind=kind, amount_cents="1200"))

    if kind == "refund":
        sent = [int(r["amount_cents"]) for r in td.refunds(data_dir)]
    else:
        sent = [int(e["amount_minor"]) for e in td.entries(data_dir)]
    assert sent == [1200], f"{len(sent)} compensations ({sum(sent)}) for one dispute"
    assert all(r.get("ok") or r.get("code") == "in_progress" for r in results), results
    assert td.disputes(data_dir)[0]["status"] == "resolved"


# --- stripe_checkout (transport stubbed; the fixture refuses sockets) -----------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_clicks_on_pay_send_one_idempotency_key(tmp_path, monkeypatch, round_):
    import json as _json
    tfa.stripe_shop(tmp_path, monkeypatch)
    keys = []
    lock = threading.Lock()

    def fake_transport(url, data, headers, method):
        assert url.startswith("https://api.stripe.com/"), url
        with lock:
            keys.append(dict(headers).get("Idempotency-Key"))
        time.sleep(0.02)
        return 200, _json.dumps({"id": "cs_1",
                                 "url": "https://checkout.stripe.com/pay/x"}).encode()

    monkeypatch.setattr(
        object_stripe, "create_checkout_session",
        lambda config, **kw: tfa._REAL_CREATE_SESSION(config, transport=fake_transport, **kw))
    results = race(3, lambda i: object_execution.execute_object(
        tfa.RUNTIME, object_execution.ObjectExecutionRequest(
            "action_stripe_checkout", method="POST",
            payload={"token": "tok-abcdefghijklmnop"}),
        roots=[tfa.tsw.PAYMENTS_OBJECTS]).result)

    assert all(r["status"] == 200 for r in results), results
    assert len(keys) == 3 and len(set(keys)) == 1 and keys[0], keys
