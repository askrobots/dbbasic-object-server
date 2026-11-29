"""The lines of signed-for receipts and shipped shipments: a settled
parent keeps its lines, and the ordinary moves around it still work.

tests/test_findings_money_gates.py holds the reproductions (a line moved
out of a received receipt, or a shipped shipment, and then edited). This
file is the rest of the change: hook_receipt_lines and hook_shipment_lines
check the parent a line is ON as well as the one it is going to, run on
delete, and refuse when a parent that exists cannot be read.
"""

import pytest

import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    fresh_handler_index, fulfilment_site, must, ok, received_delivery, shipped_parcel,
)


def refused(result, *, code, status=409):
    got, body = result
    assert got == status and body.get("code") == code, (got, body)
    return body


# --- receipt lines -------------------------------------------------------------------


def test_a_line_moves_freely_between_two_open_receipts(tmp_path, monkeypatch):
    """The both-parents check must not have frozen the ordinary case: the
    clerk put the line on the wrong (still open) receipt."""
    site = fulfilment_site(tmp_path, monkeypatch)
    ok(site.post("orders", "ann", {"id": "po1", "doc_type": "purchase", "number": "PO-1",
                                   "customer_name": "Supplier"}), "purchase order")
    ok(site.post("order_lines", "ann", {"id": "pol1", "order_id": "po1", "description": "mugs",
                                        "quantity": "10", "unit_price_cents": "500"}), "po line")
    ok(site.post("receipts", "ann", {"id": "rc1", "order_id": "po1"}), "receipt")
    ok(site.post("receipts", "ann", {"id": "rc2", "order_id": "po1"}), "second receipt")
    ok(site.post("receipt_lines", "ann", {"id": "rl1", "receipt_id": "rc1",
                                          "order_line_id": "pol1", "quantity_received": "4"}),
       "line")

    ok(site.put("receipt_lines", "rl1", "ann", {"receipt_id": "rc2"}), "move between open receipts")
    ok(site.put("receipt_lines", "rl1", "ann", {"quantity_received": "6"}), "and edit it there")

    stored = site.get("receipt_lines", "rl1")
    assert (stored["receipt_id"], stored["quantity_received"]) == ("rc2", "6")


def test_a_line_cannot_be_moved_into_a_received_receipt(tmp_path, monkeypatch):
    """The direction the hook always checked, still checked."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)
    ok(site.post("order_lines", "ann", {"id": "pol2", "order_id": "po1", "description": "lids",
                                        "quantity": "5", "unit_price_cents": "100"}), "po line")
    ok(site.post("receipt_lines", "ann", {"id": "rl2", "receipt_id": "rc2",
                                          "order_line_id": "pol2", "quantity_received": "5"}),
       "line on the open receipt")

    body = refused(site.put("receipt_lines", "rl2", "ann", {"receipt_id": "rc1"}),
                   code="hook_rejected")

    assert "Receipt rc1 is already received" in body["error"]
    assert site.get("receipt_lines", "rl2")["receipt_id"] == "rc2"


def test_the_refusal_names_the_receipt_the_line_is_leaving(tmp_path, monkeypatch):
    """Somebody told "no" needs to know which of the two receipts is the
    settled one."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)

    body = refused(site.put("receipt_lines", "rl1", "ann", {"receipt_id": "rc2"}),
                   code="hook_rejected")

    assert "Receipt rc1 is already received" in body["error"]


def test_the_admin_token_cannot_edit_or_delete_a_signed_for_line(tmp_path, monkeypatch):
    """No rule grants a signed-in user delete on receipt_lines, which is
    what protected them before the hook ran on delete. The admin token is
    not bound by rules, and a settled delivery is settled for it too."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)
    ok(site.post("receipt_lines", "ann", {"id": "rl-open", "receipt_id": "rc2",
                                          "order_line_id": "pol1", "quantity_received": "0",
                                          "discrepancy_note": "nothing in this carton"}),
       "a line on the open receipt")

    refused(site.put("receipt_lines", "rl1", "admin", {"quantity_received": "1"}),
            code="hook_rejected")
    refused(site.delete("receipt_lines", "rl1", "admin"), code="hook_rejected")
    assert site.get("receipt_lines", "rl1")["quantity_received"] == "10"

    ok(site.delete("receipt_lines", "rl-open", "admin"), "a line of an open receipt")
    assert not site.exists("receipt_lines", "rl-open")


def test_the_receiving_writer_still_adds_lines_at_the_storage_level(tmp_path, monkeypatch):
    """action_receive_goods writes receipt_lines through object_records and
    carries its own checks; the hook does not gate it."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)

    object_records.create_collection_record(
        "receipt_lines", {"id": "rl-sys", "receipt_id": "rc2", "order_line_id": "pol1",
                          "quantity_received": "0", "discrepancy_note": "short", "owner_id": "ann"},
        base_dir=site.data, actor="action_receive_goods")
    assert site.exists("receipt_lines", "rl-sys")


# --- shipment lines ------------------------------------------------------------------


def test_a_line_moves_freely_between_two_open_shipments(tmp_path, monkeypatch):
    site = fulfilment_site(tmp_path, monkeypatch)
    ok(site.post("orders", "ann", {"id": "so1", "doc_type": "sale", "number": "SO-1",
                                   "customer_name": "Customer"}), "sales order")
    ok(site.post("order_lines", "ann", {"id": "sol1", "order_id": "so1", "description": "mugs",
                                        "quantity": "3", "unit_price_cents": "900"}), "so line")
    ok(site.post("shipments", "ann", {"id": "sh1", "order_id": "so1"}), "shipment")
    ok(site.post("shipments", "ann", {"id": "sh2", "order_id": "so1"}), "second shipment")
    ok(site.post("shipment_lines", "ann", {"id": "sl1", "shipment_id": "sh1",
                                           "order_line_id": "sol1", "quantity": "2"}), "line")

    ok(site.put("shipment_lines", "sl1", "ann", {"shipment_id": "sh2"}), "move between open boxes")
    ok(site.put("shipment_lines", "sl1", "ann", {"quantity": "3"}), "and edit it there")

    stored = site.get("shipment_lines", "sl1")
    assert (stored["shipment_id"], stored["quantity"]) == ("sh2", "3")


def test_the_refusal_names_the_shipment_the_line_is_leaving_and_admin_is_bound_too(
        tmp_path, monkeypatch):
    site = fulfilment_site(tmp_path, monkeypatch)
    shipped_parcel(site)

    body = refused(site.put("shipment_lines", "sl1", "ann", {"shipment_id": "sh2"}),
                   code="hook_rejected")
    assert "Shipment sh1 is already shipped" in body["error"]

    refused(site.put("shipment_lines", "sl1", "admin", {"shipment_id": "sh2"}),
            code="hook_rejected")
    refused(site.delete("shipment_lines", "sl1", "admin"), code="hook_rejected")
    stored = site.get("shipment_lines", "sl1")
    assert (stored["shipment_id"], stored["quantity"]) == ("sh1", "3")


@pytest.mark.parametrize("collection,parent,record_id,change,build", [
    ("receipt_lines", "receipts", "rl1", {"quantity_received": "1"}, received_delivery),
    ("shipment_lines", "shipments", "sl1", {"quantity": "1"}, shipped_parcel),
])
def test_a_line_whose_parent_cannot_be_read_is_refused(tmp_path, monkeypatch, collection, parent,
                                                       record_id, change, build):
    """Both hooks answered None -- allow -- for ANY failure to load the
    parent, meaning "relation validation owns a missing parent". A parent
    that exists and cannot be read is not missing: the settled gate must
    not open because it could not look."""
    site = fulfilment_site(tmp_path, monkeypatch)
    build(site)
    before = site.get(collection, record_id)
    real = object_records.get_collection_record

    def get(name, *args, **kwargs):
        if name == parent:
            raise OSError(f"simulated: {parent} is unreadable")
        return real(name, *args, **kwargs)

    monkeypatch.setattr(object_records, "get_collection_record", get)
    status, body = site.put(collection, record_id, "ann", change)
    monkeypatch.setattr(object_records, "get_collection_record", real)

    must(body.get("code") == "hook_rejected", f"not refused by the hook: {status} {body}")
    assert "could not be read" in body["error"]
    assert site.get(collection, record_id) == before
