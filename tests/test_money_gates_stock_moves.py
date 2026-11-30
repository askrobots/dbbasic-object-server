"""stock_moves after they are written: the ledger is append-only for the
people who use it, repairable by an admin, and untouched for the trusted
writers that feed it.

tests/test_findings_money_gates.py holds the reproductions (a purchase
edited to -1000, a write-off turned into a receipt, a move deleted). This
file states the position hook_stock_moves now takes:

  * somebody who is not an admin can change nothing about a move and
    cannot delete one -- the correction is a compensating move;
  * an admin can do both, and an admin's edit still passes the shape gates
    (positive quantity, a loss leaves a location and goes nowhere);
  * receipt posting, order fulfilment, counts and returns write through
    object_records and are not gated by the hook.
"""

from decimal import Decimal

import pytest

import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    fresh_handler_index, move, ok, on_hand, stock_site,
)


def hook_refused(result, status=409):
    got, body = result
    assert got == status and body.get("code") == "hook_rejected", (got, body)
    return body["error"]


def validation_refused(result):
    """The schema's own field rules (`exclusive_min`, `required_when`): the
    ordinary validation 400, which carries no code, and the same for every
    writer, not only the ones that pass a hook."""
    got, body = result
    assert got == 400 and body.get("code") is None, (got, body)
    return body["error"]


def forbidden(result):
    """The ledger is append-only for the person who recorded a move: the
    rules grant create and read only and deny the owner fallback for update
    and delete. That is a permission refusal now, not a hook one."""
    got, body = result
    assert got == 403 and body.get("code") == "forbidden", (got, body)


@pytest.mark.parametrize("change", [
    {"quantity": "9"},
    {"quantity": "11"},
    {"product_id": "other"},
    {"to_location_id": "back"},
    {"from_location_id": "shelf"},
    {"unit_cost_cents": "1"},
    {"reason": "adjustment"},
    {"reference": "orders/somebody-elses"},
    {"occurred_at": "2020-01-01T00:00:00Z"},
], ids=lambda change: next(iter(change)))
def test_the_owner_cannot_edit_any_field_of_a_stock_move(tmp_path, monkeypatch, change):
    site = stock_site(tmp_path, monkeypatch)
    ok(site.post("products", "ann", {"id": "other", "name": "Other"}), "second product")
    ok(site.post("locations", "ann", {"id": "back", "name": "Back room"}), "second location")
    ok(move(site, "m1", to_location_id="shelf", quantity="10", unit_cost_cents="800",
            reason="purchase"), "purchase")
    before = site.get("stock_moves", "m1")

    forbidden(site.put("stock_moves", "m1", "ann", change))

    assert site.get("stock_moves", "m1") == before
    assert on_hand(site) == 10


def test_the_owner_cannot_delete_a_move(tmp_path, monkeypatch):
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")

    forbidden(site.delete("stock_moves", "m1", "ann"))

    assert site.exists("stock_moves", "m1") and on_hand(site) == 10


def test_the_correction_for_a_wrong_move_is_a_compensating_move(tmp_path, monkeypatch):
    """What the refusal tells the owner to do, done: ten were booked in and
    only eight arrived, so two go back out as an adjustment."""
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")
    forbidden(site.put("stock_moves", "m1", "ann", {"quantity": "8"}))

    ok(move(site, "m2", from_location_id="shelf", quantity="2", reason="adjustment"), "correction")

    assert on_hand(site) == 8
    assert [row["id"] for row in site.rows("stock_moves")] == ["m1", "m2"]


def test_an_admin_can_repair_a_move_but_not_into_a_shape_a_create_would_refuse(tmp_path, monkeypatch):
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", unit_cost_cents="800",
            reason="purchase"), "purchase")
    ok(move(site, "m2", from_location_id="shelf", quantity="1", reason="waste"), "waste")

    ok(site.put("stock_moves", "m1", "admin", {"quantity": "8"}), "admin corrects the count")
    assert on_hand(site) == 7

    error = validation_refused(site.put("stock_moves", "m1", "admin", {"quantity": "-1000"}))
    assert "'quantity' must be greater than 0" in error
    error = hook_refused(site.put("stock_moves", "m2", "admin", {"to_location_id": "shelf"}),
                         status=400)
    assert "cannot have a destination" in error
    error = validation_refused(site.put("stock_moves", "m2", "admin", {"from_location_id": ""}))
    assert "'from_location_id' is required when reason is one of waste" in error
    assert Decimal(site.get("stock_moves", "m1")["quantity"]) == 8
    assert site.get("stock_moves", "m2")["to_location_id"] == ""


def test_an_admin_edit_never_restamps_the_cost(tmp_path, monkeypatch):
    """The cost is a point-in-time fact stamped at the moment of movement.
    An admin correcting a quantity later must not re-price the move at
    today's product cost."""
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")
    assert site.get("stock_moves", "m1")["unit_cost_cents"] == "500"
    ok(site.put("products", "mug", "ann", {"cost_cents": "900"}), "the product is repriced")

    ok(site.put("stock_moves", "m1", "admin", {"quantity": "8"}), "admin corrects the count")

    assert site.get("stock_moves", "m1")["unit_cost_cents"] == "500"


def test_an_admin_can_delete_a_move(tmp_path, monkeypatch):
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")

    ok(site.delete("stock_moves", "m1", "admin"), "admin delete")

    assert not site.exists("stock_moves", "m1") and on_hand(site) == 0


def test_storage_level_writers_still_write_moves(tmp_path, monkeypatch):
    """receipt_posting, order_fulfillment, apply_count and
    disposition_return create moves through object_records. No hook runs
    for them, so the freeze cannot have reached them."""
    site = stock_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "stock_moves", {"id": "m-recv", "product_id": "mug", "to_location_id": "shelf",
                        "quantity": "6", "unit_cost_cents": "800", "reason": "purchase",
                        "reference": "receipts/rc1", "owner_id": "ann"},
        base_dir=site.data, actor="receipt_posting")
    object_records.create_collection_record(
        "stock_moves", {"id": "m-sale", "product_id": "mug", "from_location_id": "shelf",
                        "quantity": "2", "unit_cost_cents": "800", "reason": "sale",
                        "reference": "shipments/sh1", "owner_id": "ann"},
        base_dir=site.data, actor="order_fulfillment")

    assert on_hand(site) == 4


def test_a_move_whose_product_cannot_be_read_is_refused_not_left_uncosted(tmp_path, monkeypatch):
    """The other fallback in the stamp: products could not be READ (as
    opposed to: no such product, which relation validation reports). It
    used to return None and let the move land with no cost at all."""
    site = stock_site(tmp_path, monkeypatch)
    real = object_records.get_collection_record

    def get(collection, record_id, *args, **kwargs):
        if collection == "products":
            raise OSError("simulated: products is unreadable")
        return real(collection, record_id, *args, **kwargs)

    monkeypatch.setattr(object_records, "get_collection_record", get)
    status, body = move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase")
    monkeypatch.setattr(object_records, "get_collection_record", real)

    assert status >= 400 and "could not be read" in body.get("error", ""), (status, body)
    assert not site.exists("stock_moves", "m1")
