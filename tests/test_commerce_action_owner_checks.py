"""Do five commerce actions check whose records they change?

A reviewer suspected, without running anything, that receive_goods,
create_shipment, disposition_return, dropship_order and buy_label let any
signed-in user act on anybody's records. Each of them reads its record
straight from storage and writes back through trusted server-side writes,
so the collection API's row filters never run: the action is the only gate.

Each test here drives the real ASGI app with enforcement ON (the harness
from tests/test_findings_access_control.py): alice owns the records, bob is
a registered stranger, and the package's own execute rule lets both of them
run the action. The controls first prove that the collection API refuses
bob the same record and that alice can still do the thing herself, so a
pass cannot come from locking everybody out.

All five were seen to FAIL before the fix (bob's request succeeded and
wrote: a receipt shelving alice's purchase order, a shipment of alice's
order, alice's return dispositioned and closed, a purchase order committing
alice to buy from bob's choice of vendor, and a tracking number stamped on
alice's parcel). They now answer as a missing record does.
"""

from __future__ import annotations

import pytest

from test_findings_access_control import (  # noqa: F401  (make_site is a fixture)
    _json,
    _text,
    make_site,
    precondition,
)


def _api_refuses(site, bob, collection, record_id):
    direct = site.call(f"/collections/{collection}/records/{record_id}", headers=bob)
    precondition(direct.status == 404,  # hidden like a missing row
                 f"control: the API lets bob read {collection}/{record_id}: {direct.status}")


def _purchase_order(site, order_id="po-1", owner="alice"):
    site.create("orders", {
        "id": order_id, "doc_type": "purchase", "number": f"PO-{order_id}",
        "customer_name": "Alice Supplier", "status": "confirmed", "owner_id": owner})
    site.create("order_lines", {
        "id": f"{order_id}-l1", "order_id": order_id, "description": "Pallet",
        "quantity": "2", "unit_price_cents": "400", "line_total_cents": "800",
        "owner_id": owner})


def _sale_order(site, order_id="so-1", owner="alice", status="confirmed"):
    site.create("orders", {
        "id": order_id, "doc_type": "sale", "number": f"SO-{order_id}",
        "customer_name": "Carol Customer", "status": status, "owner_id": owner})
    site.create("order_lines", {
        "id": f"{order_id}-l1", "order_id": order_id, "description": "Widget",
        "quantity": "2", "unit_price_cents": "1000", "line_total_cents": "2000",
        "owner_id": owner})


# --- receive_goods ------------------------------------------------------------

def test_a_stranger_cannot_receive_goods_against_someone_elses_purchase_order(make_site):
    site = make_site("app-receiving")
    alice, bob = site.user("alice"), site.user("bob")
    _purchase_order(site, "po-1")
    _purchase_order(site, "po-mine")
    _api_refuses(site, bob, "orders", "po-1")
    mine = site.execute("action_receive_goods", {"order_id": "po-mine"}, alice)
    precondition(mine.status == 200 and _json(mine).get("receipt_id"),
                 f"control: alice cannot receive her own PO: {mine.status} {_text(mine)[:200]}")
    before = len(site.rows("receipts"))

    response = site.execute("action_receive_goods", {"order_id": "po-1"}, bob)
    assert response.status in (403, 404) and len(site.rows("receipts")) == before, (
        f"bob got HTTP {response.status} and {len(site.rows('receipts')) - before} "
        f"receipt(s) were booked against alice's purchase order")


# --- create_shipment ----------------------------------------------------------

def test_a_stranger_cannot_raise_a_shipment_of_someone_elses_order(make_site):
    site = make_site("app-shipping")
    alice, bob = site.user("alice"), site.user("bob")
    _sale_order(site, "so-1")
    _sale_order(site, "so-mine")
    _api_refuses(site, bob, "orders", "so-1")
    mine = site.execute("action_create_shipment", {"order_id": "so-mine"}, alice)
    precondition(mine.status == 200 and _json(mine).get("shipment_id"),
                 f"control: alice cannot ship her own order: {mine.status} {_text(mine)[:200]}")
    before = len(site.rows("shipments"))

    response = site.execute("action_create_shipment", {"order_id": "so-1"}, bob)
    assert response.status in (403, 404) and len(site.rows("shipments")) == before, (
        f"bob got HTTP {response.status} and raised "
        f"{len(site.rows('shipments')) - before} shipment(s) of alice's order")


# --- dropship_order -----------------------------------------------------------

def test_a_stranger_cannot_drop_ship_someone_elses_order(make_site):
    site = make_site("app-orders")
    alice, bob = site.user("alice"), site.user("bob")
    _sale_order(site, "so-1")
    _sale_order(site, "so-mine")
    _api_refuses(site, bob, "orders", "so-1")
    mine = site.execute("action_dropship_order",
                        {"order_id": "so-mine", "vendor_id": "v-1",
                         "vendor_name": "Kiln"}, alice)
    precondition(mine.status == 200 and _json(mine).get("purchase_order_id"),
                 f"control: alice cannot drop-ship her own order: {mine.status} {_text(mine)[:200]}")
    before = len(site.rows("orders"))

    response = site.execute("action_dropship_order",
                            {"order_id": "so-1", "vendor_id": "v-bob",
                             "vendor_name": "Bob's Cousin"}, bob)
    after = site.row("orders", "so-1")
    assert response.status in (403, 404) and len(site.rows("orders")) == before \
        and not after.get("linked_order_id"), (
        f"bob got HTTP {response.status}; alice's order is now linked to "
        f"{after.get('linked_order_id')!r} from vendor {after.get('vendor_id')!r}")


# --- buy_label ----------------------------------------------------------------

def _shipment(site, shipment_id, owner="alice", direction="outbound", status="packed"):
    site.create("shipments", {
        "id": shipment_id, "order_id": "so-1", "direction": direction,
        "status": status, "carrier": "Royal Mail", "owner_id": owner})


def test_a_stranger_cannot_put_a_label_on_someone_elses_shipment(make_site):
    site = make_site("app-shipping", "app-settings")
    alice, bob = site.user("alice"), site.user("bob")
    site.create("app_settings", {"id": "s-carrier", "key": "carrier.provider",
                                 "value": "manual"})
    _sale_order(site, "so-1")
    _shipment(site, "sh-1")
    _shipment(site, "sh-mine")
    _api_refuses(site, bob, "shipments", "sh-1")
    mine = site.execute("action_buy_label",
                        {"shipment_id": "sh-mine", "tracking_number": "AL123"}, alice)
    precondition(mine.status == 200 and site.row("shipments", "sh-mine")["tracking_number"] == "AL123",
                 f"control: alice cannot label her own parcel: {mine.status} {_text(mine)[:200]}")

    response = site.execute("action_buy_label",
                            {"shipment_id": "sh-1", "tracking_number": "BOB-FAKE"}, bob)
    after = site.row("shipments", "sh-1")
    assert response.status in (403, 404) and after.get("tracking_number", "") == "", (
        f"bob got HTTP {response.status}; alice's parcel now carries tracking "
        f"number {after.get('tracking_number')!r}")


# --- disposition_return -------------------------------------------------------

def _received_return(site, suffix, owner="alice"):
    """An authorized RMA whose parcel has arrived. Its line names no product,
    so nothing needs a stock location: the action can complete."""
    shipment_id = f"in-{suffix}"
    _shipment(site, shipment_id, owner=owner, direction="inbound", status="received")
    site.create("shipment_lines", {
        "id": f"{shipment_id}-l1", "shipment_id": shipment_id,
        "order_line_id": "so-1-l1", "description": "Widget", "quantity": "1",
        "owner_id": owner})
    site.create("return_authorizations", {
        "id": f"rma-{suffix}", "order_id": "so-1", "shipment_id": shipment_id,
        "reason": "no_longer_wanted", "status": "authorized", "owner_id": owner})
    return shipment_id


def test_a_stranger_cannot_disposition_someone_elses_return(make_site):
    site = make_site("app-returns")
    alice, bob = site.user("alice"), site.user("bob")
    _sale_order(site, "so-1", status="delivered")
    theirs = _received_return(site, "a")
    own = _received_return(site, "mine")
    _api_refuses(site, bob, "shipments", theirs)
    mine = site.execute("action_disposition_return", {
        "shipment_id": own, "refund": "none",
        "lines": [{"shipment_line_id": f"{own}-l1", "disposition": "restock",
                   "quantity": "1"}]}, alice)
    precondition(mine.status == 200 and site.row("shipments", own)["status"] == "dispositioned",
                 f"control: alice cannot disposition her own return: {mine.status} {_text(mine)[:300]}")

    response = site.execute("action_disposition_return", {
        "shipment_id": theirs, "refund": "none",
        "lines": [{"shipment_line_id": f"{theirs}-l1", "disposition": "dispose",
                   "quantity": "1"}]}, bob)
    shipment = site.row("shipments", theirs)
    rma = site.row("return_authorizations", "rma-a")
    assert response.status in (403, 404) and shipment["status"] == "received" \
        and rma["status"] == "authorized", (
        f"bob got HTTP {response.status}; alice's return is now "
        f"shipment={shipment['status']!r} rma={rma['status']!r}")
