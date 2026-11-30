"""Stock by the litre: decimal quantities, evaporation and shrinkage, and a
count that says when a shortage is more than this product normally loses.

Quantities were already `number` and folded with Decimal (object_stock), so
the question was not "add decimals" but "do they stay exact everywhere a
quantity is read": the level, the moving average a sale is costed at, the
variance a count computes and the journal it books. Each is checked here
through the real ASGI app against figures worked by hand in the comments.

App-assets is deliberately NOT installed: the expected-loss flag must work
without it (the loss event it would open is a soft dependency).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import object_records
import object_stock
from scripts.try_package import Sandbox


class Shop:
    def __init__(self, box):
        self.box = box
        self.acct = {}
        for name, kind in (("Inventory", "asset"), ("Shrinkage", "expense"), ("Evaporation", "expense")):
            self.acct[name] = self.create("fin_accounts", {"name": name, "account_type": kind})
        for key, name in (("inventory.journal.inventory_account", "Inventory"),
                          ("inventory.journal.shrinkage_account", "Shrinkage"),
                          ("inventory.journal.evaporation_account", "Evaporation")):
            assert box.call("admin", "POST", "/collections/app_settings/records",
                            {"key": key, "value": self.acct[name]})[0] == 201

    def create(self, collection, record, expect=201):
        status, body = self.box.call("dan", "POST", f"/collections/{collection}/records",
                                     {"owner_id": "dan", **record})
        assert status == expect, (collection, status, body)
        return body["record"]["id"] if status == 201 else body

    def count(self, **body):
        return self.box.call("dan", "POST", "/objects/action_apply_count", body)

    def journal_lines(self, marker):
        data = self.box.data_dir
        journal = next(j for j in object_records.read_collection_records("fin_journals", base_dir=data)
                       if j.get("generated_from") == marker)
        names = {v: k for k, v in self.acct.items()}
        return {(names[l["account_id"]], int(l["debit_cents"] or 0), int(l["credit_cents"] or 0))
                for l in object_records.read_collection_records("fin_journal_lines", base_dir=data)
                if l["journal_id"] == journal["id"]}


@pytest.fixture
def shop():
    with Sandbox(["app-catalog", "app-finance", "app-settings"]) as box:
        box.add_user("dan", roles=["owner"])     # the owner keeps the books (decision 5)
        yield Shop(box)


def _cask(shop, expected_bps="250"):
    product = shop.create("products", {"name": "Whisky (cask)", "unit": "L", "cost_cents": 1_100,
                                       "expected_loss_bps": expected_bps})
    store = shop.create("locations", {"name": "Bonded store", "location_type": "warehouse"})
    return product, store


def test_decimal_quantities_keep_levels_average_cost_and_counts_exact(shop):
    product, store = _cask(shop)
    shop.create("stock_moves", {"product_id": product, "to_location_id": store, "quantity": "100",
                                "unit_cost_cents": 1_000, "reason": "purchase", "occurred_at": "2025-01-05"})
    shop.create("stock_moves", {"product_id": product, "to_location_id": store, "quantity": "50.5",
                                "unit_cost_cents": 1_300, "reason": "purchase", "occurred_at": "2025-02-05"})
    # Moving average: (100 x 1000 + 50.5 x 1300) / 150.5 = 165650 / 150.5 = 1100.66 -> 1101.
    sale = shop.create("stock_moves", {"product_id": product, "from_location_id": store, "quantity": "10.25",
                                       "reason": "sale", "occurred_at": "2025-03-01"})
    status, body = shop.box.call("dan", "GET", f"/collections/stock_moves/records/{sale}")
    assert body["record"]["unit_cost_cents"] == "1101"
    data = shop.box.data_dir
    assert object_stock.total_quantity(product, base_dir=data, owner="dan") == Decimal("140.25")
    assert object_stock.average_cost_for_product(product, base_dir=data, owner="dan") == 1101
    # Count 137.1 of a book 140.25: 3.15 short = 224.6 bps, inside the 250 expected.
    status, body = shop.count(product_id=product, location_id=store, counted_qty="137.1",
                              counted_on="2025-06-30", reason="evaporation")
    assert status == 200, body
    assert (body["variance"], body["on_hand_before"]) == ("-3.15", "140.25")
    assert body["expected_loss"] == {"expected_bps": 250, "actual_bps": 225, "above_expected": False}
    # 3.15 L x 11.00 = 34.65: 3465 cents, to the evaporation account.
    assert shop.journal_lines(f"stock_moves/{body['move_id']}") == {("Evaporation", 3_465, 0),
                                                                    ("Inventory", 0, 3_465)}
    status, move = shop.box.call("dan", "GET", f"/collections/stock_moves/records/{body['move_id']}")
    assert move["record"]["reason"] == "evaporation" and move["record"]["quantity"] == "3.15"
    assert object_stock.total_quantity(product, base_dir=data, owner="dan") == Decimal("137.1")
    # A second count against the new state is an ordinary count: 137.1 -> 137.1 is no variance.
    status, body = shop.count(product_id=product, location_id=store, counted_qty="137.10")
    assert status == 200 and body["variance"] == "0"


def test_a_shortage_above_normal_is_flagged_even_without_app_assets(shop):
    product, store = _cask(shop, expected_bps="200")
    shop.create("stock_moves", {"product_id": product, "to_location_id": store, "quantity": "200.5",
                                "unit_cost_cents": 1_100, "reason": "purchase"})
    # 194.2 of 200.5: 6.3 short = 314.2 bps, above 200.
    status, body = shop.count(product_id=product, location_id=store, counted_qty="194.2", reason="shrinkage")
    assert status == 200
    assert body["expected_loss"]["above_expected"] is True and body["expected_loss"]["actual_bps"] == 314
    assert "not installed" in body["expected_loss"]["loss_event"]["skipped"]
    # Shrinkage has no account of its own beyond the shrinkage account.
    assert shop.journal_lines(f"stock_moves/{body['move_id']}") == {("Shrinkage", 6_930, 0),
                                                                    ("Inventory", 0, 6_930)}


def test_a_product_with_no_expectation_flags_nothing_and_an_overage_is_no_loss(shop):
    product, store = _cask(shop, expected_bps="")
    shop.create("stock_moves", {"product_id": product, "to_location_id": store, "quantity": "10",
                                "reason": "purchase"})
    status, body = shop.count(product_id=product, location_id=store, counted_qty="9")
    assert status == 200 and "expected_loss" not in body
    status, body = shop.count(product_id=product, location_id=store, counted_qty="12", reason="evaporation")
    assert status == 400 and "cannot add stock" in body["error"]
    status, body = shop.count(product_id=product, location_id=store, counted_qty="8", reason="theft")
    assert status == 400


def test_evaporation_and_shrinkage_are_loss_moves_that_leave_a_shelf(shop):
    product, store = _cask(shop)
    shop.create("stock_moves", {"product_id": product, "to_location_id": store, "quantity": "10",
                                "reason": "purchase"})
    for reason in ("evaporation", "shrinkage"):
        shop.create("stock_moves", {"product_id": product, "quantity": "0.5", "reason": reason}, expect=400)
        shop.create("stock_moves", {"product_id": product, "from_location_id": store, "to_location_id": store,
                                    "quantity": "0.5", "reason": reason}, expect=400)
        shop.create("stock_moves", {"product_id": product, "from_location_id": store, "quantity": "0.25",
                                    "reason": reason})
    assert object_stock.total_quantity(product, base_dir=shop.box.data_dir, owner="dan") == Decimal("9.50")
