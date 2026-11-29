"""The fulfilment actions under a double click, raced for real.

Each action here reads the state it decides on (what has shipped, what has
been received, whether a return was dispositioned, whether the order is
already drop-shipped), then writes the documents that follow from it.
Without a claim, two submits that both read before either wrote both
wrote: two shipments for one order, two receipts for one pallet, two
refunds for one returned mug, two purchase orders to a vendor.

The races are released together by a barrier (tests/test_commerce_action_
races.race) and widened with a short sleep after the read each action
decides from, so every thread has read before any writes. Every test here
was run against the unfixed action and failed.

NO NETWORK. Nothing in these actions calls out, and an autouse fixture
refuses sockets and urllib so a regression that tried would fail here.
"""

from __future__ import annotations

import socket
import urllib.request

import pytest

import object_records
import test_commerce_action_races as tcr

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


def _busy_or_ok(result):
    return result.get("ok") or result.get("code") == "in_progress"


# --- disposition_return ---------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_dispositions_of_one_return_move_and_refund_once(
        tmp_path, monkeypatch, round_):
    """Four clicks on "restock and refund". Every one read the parcel as
    `received` before any wrote; only one may put the mug back and send the
    money."""
    import test_returns as tr
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    created = tr.authorized_return(root)
    tr.receive(data_dir, created["shipment_id"])
    line_id = tr.shipment_lines(data_dir, created["shipment_id"])[0]["id"]
    before = tr.on_shelf(data_dir)
    tcr.widen(monkeypatch, "shipment_lines")   # between the status look and the writes

    results = tcr.race(4, lambda i: tr.disposition(
        root, shipment_id=created["shipment_id"], refund="full",
        lines=[{"shipment_line_id": line_id, "disposition": "restock",
                "quantity": "1"}]))

    refunds = tr.refunds(data_dir)
    assert len(refunds) == 1, f"{len(refunds)} refunds for one returned mug"
    assert len(tr.moves(data_dir, "return")) == 1
    assert tr.on_shelf(data_dir) == before + 1
    assert all(_busy_or_ok(r) for r in results), results
    assert sum(1 for r in results if r.get("refund_id")) == 1, results
    parcel = object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)
    assert parcel["status"] == "dispositioned"
    assert parcel["action_claim"] == ""


# --- receive_goods --------------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_receipts_of_one_pallet_book_it_once(tmp_path, monkeypatch, round_):
    """A double click on "Receive everything" for a PO of 10: every submit
    read 10 outstanding before any wrote. Stock posting follows the
    receipt lines, so a second receipt is 10 mugs nobody delivered."""
    import test_receiving as trc
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch)
    tcr.widen(monkeypatch, "receipt_lines")

    results = tcr.race(4, lambda i: trc.receive(root, order_id="po-1"))

    received = sum(int(line["quantity_received"])
                   for line in trc.receipt_lines(data_dir))
    assert received == 10, f"{received} received against a PO of 10"
    assert len(trc.receipts(data_dir)) == 1
    assert all(_busy_or_ok(r) for r in results), results
    assert sum(1 for r in results if r.get("receipt_id")) == 1, results
    po = object_records.get_collection_record("orders", "po-1", base_dir=data_dir)
    assert po["action_claim"] == ""


# --- create_shipment ------------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_ship_it_clicks_raise_one_shipment(tmp_path, monkeypatch, round_):
    """Two boxes for one order: the second is a second set of goods leaving
    the shelf the moment either reaches `shipped`."""
    import test_shipping as tsh
    data_dir, root = tsh.stocked_shop(tmp_path, monkeypatch)
    tcr.widen(monkeypatch, "shipment_lines")

    results = tcr.race(4, lambda i: tsh.create_shipment(root, order_id="ord-1"))

    shipped = sum(int(line["quantity"]) for line in tsh.shipment_lines(data_dir))
    assert shipped == 3, f"{shipped} units on shipments for an order of 3"
    assert len(tsh.shipments(data_dir)) == 1
    assert all(_busy_or_ok(r) for r in results), results
    assert sum(1 for r in results if r.get("shipment_id")) == 1, results


# --- dropship_order -------------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_dropships_of_one_order_raise_one_purchase_order(
        tmp_path, monkeypatch, round_):
    """"One sale order spawns exactly one PO" was checked against
    linked_order_id as read at the start; four clicks all read it blank."""
    import test_dropship as tds
    data_dir, root = tds.shop_that_can_dropship(tmp_path, monkeypatch)
    tcr.widen(monkeypatch, "order_lines")

    results = tcr.race(4, lambda i: tds.dropship(root))

    pos = tds.orders_of(data_dir, "purchase")
    assert len(pos) == 1, f"{len(pos)} purchase orders for one sale"
    assert len(tds.lines_of(data_dir, pos[0]["id"])) == 1
    sale = object_records.get_collection_record("orders", "ord-1", base_dir=data_dir)
    assert sale["linked_order_id"] == pos[0]["id"]
    assert sale["action_claim"] == ""
    assert all(r.get("ok") or r.get("status") == 409 for r in results), results
    assert sum(1 for r in results if r.get("ok")) == 1, results


# --- authorize_return -----------------------------------------------------------

@pytest.mark.parametrize("round_", range(ROUNDS))
def test_racing_return_authorizations_cannot_promise_more_than_shipped(
        tmp_path, monkeypatch, round_):
    """Three mugs went out. Four people on the phone each authorize the
    return of three: before the claim every one read 3 returnable."""
    import test_returns as tr
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    tcr.widen(monkeypatch, "shipment_lines")

    results = tcr.race(4, lambda i: tr.authorized_return(
        root, lines=[{"order_line_id": "line-1", "quantity": "3"}]))

    inbound = {s["id"] for s in tr.shipments(data_dir) if s["direction"] == "inbound"}
    promised = sum(int(line["quantity"]) for line in tr.shipment_lines(data_dir)
                   if line["shipment_id"] in inbound)
    assert promised == 3, f"{promised} authorized back of 3 shipped"
    assert len(tr.rmas(data_dir)) == 1
    assert all(r.get("ok") or r.get("status") == 409 for r in results), results


# --- the claim itself -----------------------------------------------------------

def _claim_stamp(minutes_ago):
    from datetime import datetime, timedelta, timezone
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return f"someone-else {when.isoformat(timespec='seconds')}"


def _plant_claim(data_dir, collection, record_id, claim):
    object_records.update_collection_record(
        collection, record_id, {"action_claim": claim},
        base_dir=data_dir, actor="test", preserve_read_only=True)


def test_a_held_claim_turns_the_next_request_away_with_nothing_written(
        tmp_path, monkeypatch):
    import test_shipping as tsh
    data_dir, root = tsh.stocked_shop(tmp_path, monkeypatch)
    _plant_claim(data_dir, "orders", "ord-1", _claim_stamp(1))

    result = tsh.create_shipment(root, order_id="ord-1")

    assert result["status"] == 409 and result["code"] == "in_progress", result
    assert tsh.shipments(data_dir) == []
    held = object_records.get_collection_record("orders", "ord-1", base_dir=data_dir)
    assert held["action_claim"].startswith("someone-else "), "not ours to clear"


def test_a_dead_requests_claim_is_taken_over_after_ten_minutes(
        tmp_path, monkeypatch):
    """A worker killed between claiming and releasing must not lock the
    order for ever; what it did write is in the history the next one reads."""
    import test_shipping as tsh
    data_dir, root = tsh.stocked_shop(tmp_path, monkeypatch)
    _plant_claim(data_dir, "orders", "ord-1", _claim_stamp(11))

    result = tsh.create_shipment(root, order_id="ord-1")

    assert result["ok"] and result["lines"] == 1, result
    order = object_records.get_collection_record("orders", "ord-1", base_dir=data_dir)
    assert order["action_claim"] == ""


def test_a_refused_request_releases_its_claim(tmp_path, monkeypatch):
    import test_receiving as trc
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch)
    refused = trc.receive(root, order_id="po-1",
                          lines=[{"order_line_id": "po-line-1",
                                  "quantity_received": "11"}])
    assert refused["status"] == 409 and refused["over_receive"]
    po = object_records.get_collection_record("orders", "po-1", base_dir=data_dir)
    assert po["action_claim"] == ""
    assert trc.receive(root, order_id="po-1")["ok"]


def test_a_request_that_fails_part_way_releases_its_claim(tmp_path, monkeypatch):
    """A write that raises is still a request that ended: the next click
    must be able to see what landed and carry on, not wait ten minutes."""
    import test_returns as tr
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    created = tr.authorized_return(root)
    tr.receive(data_dir, created["shipment_id"])
    line_id = tr.shipment_lines(data_dir, created["shipment_id"])[0]["id"]
    real = object_records.create_collection_record

    def failing(collection, *a, **k):
        if collection == "refunds":
            raise OSError("disk full while writing the refund")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "create_collection_record", failing)
    outcome = tr.run(root, "action_disposition_return", "POST", {
        "_identity": {"user_id": "shop"}, "shipment_id": created["shipment_id"],
        "refund": "full", "lines": [{"shipment_line_id": line_id,
                                     "disposition": "restock", "quantity": "1"}]})
    monkeypatch.setattr(object_records, "create_collection_record", real)
    assert outcome is None or not outcome.get("ok")
    parcel = object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)
    assert parcel["action_claim"] == "" and parcel["status"] == "received"


@pytest.mark.parametrize("collection,record", [
    ("orders", {"id": "o-squat", "doc_type": "sale", "number": "SO-9",
                "customer_name": "x", "currency": "USD", "status": "draft"}),
    ("shipments", {"id": "s-squat", "order_id": "o", "direction": "outbound",
                   "status": "open", "service": "ground"}),
])
def test_no_client_write_can_set_an_action_claim(tmp_path, monkeypatch,
                                                 collection, record):
    """read_only: an ordinary write cannot plant a claim that would lock an
    order (or a return) away from the people who work it."""
    import test_shipping as tsh
    data_dir, _root = tsh.stocked_shop(tmp_path, monkeypatch)
    with pytest.raises(ValueError):
        object_records.create_collection_record(
            collection, {**record, "action_claim": _claim_stamp(0)},
            base_dir=data_dir)
