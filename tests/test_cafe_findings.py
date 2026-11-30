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

from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


def _soon(hours=3):
    return (datetime.now() + timedelta(hours=hours)).replace(microsecond=0)


@pytest.fixture()
def cafe():
    with Sandbox(["app-shop", "app-pickup"]) as box:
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
