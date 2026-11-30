"""The counter's corrections and the box-to-box exchange, on one set of books.

Two lines of work met here: the café (Corner Cup) corrects a sale by new
records that cite the line -- a void before payment, a line refund or credit
note after -- and the exchange (BeanCo and Brewly) sends invoices and credit
notes to a trading partner's box so both companies' books agree. A sale can
be both: a counter that also invoices a business customer over the exchange.
Each test checks that a correction made at the counter keeps the two boxes
agreeing, through the HTTP API with permission enforcement on.
"""

from __future__ import annotations

import pytest

import object_records
from exchange_harness import connect, two_companies

PACKAGES = ["app-orders", "app-invoices", "app-payments", "app-bills", "app-receiving",
            "app-catalog", "app-settings", "app-counter"]


def create(box, collection, record, user="owner", expect=201):
    status, body = box.call(user, "POST", f"/collections/{collection}/records", record)
    assert status == expect, (collection, status, body)
    return body.get("record", body)


def get(box, collection, record_id):
    status, body = box.call("admin", "GET", f"/collections/{collection}/records/{record_id}")
    assert status == 200, body
    return body.get("record", body)


def stamp(box, collection, record):
    """An in-process writer's row (checkout's, here): it may set the
    read_only link an invoice line carries to the order line it bills."""
    with box.active():
        return object_records.create_collection_record(collection, record,
                                                        base_dir=box.data_dir,
                                                        preserve_read_only=True)


@pytest.fixture
def trade():
    with two_companies(PACKAGES, buyer="brewly.example", seller="beanco.example") as (
            network, buyer, seller):
        connect(buyer, seller)
        yield network, buyer, seller


def sale(seller, buyer, number, lines):
    """A sale order and its issued invoice, each invoice line linked to the
    order line it bills (as app-shop's checkout links them)."""
    order = create(seller, "orders", {"number": f"SO-{number}", "customer_name": "Brewly",
                                      "currency": "EUR", "order_date": "2026-12-01"})
    invoice = create(seller, "invoices", {"number": number, "customer_name": "Brewly",
                                          "currency": "EUR", "issue_date": "2026-12-03",
                                          "due_date": "2027-01-02", "status": "sent",
                                          "source_order_id": order["id"]})
    out = []
    for description, quantity, unit, price in lines:
        line = create(seller, "order_lines", {"order_id": order["id"],
                                              "description": description,
                                              "quantity": quantity, "unit_code": unit,
                                              "unit_price_cents": price})
        billing = stamp(seller, "invoice_lines", {
            "invoice_id": invoice["id"], "order_line_id": line["id"],
            "description": description, "quantity": quantity, "unit_code": unit,
            "unit_price_cents": str(price), "owner_id": "owner"})
        out.append((line, billing))
    return order, invoice, out


def test_a_line_of_an_invoice_sent_to_a_partner_is_not_voided_at_the_counter(trade):
    """Voiding restates our invoice by the line. Once the invoice is in the
    partner's books as signed, doing that on one box alone is exactly the
    disagreement the exchange exists to prevent: the void refuses and names
    the credit note instead, and nothing changes."""
    network, buyer, seller = trade
    order, invoice, [(beans, _), (bags, _)] = sale(
        seller, buyer, "INV-300", [("Beans", "10", "KGM", 2000), ("Bags", "10", "XBG", 30)])
    status, body = seller.send("invoices", invoice["id"], partner=buyer.domain)
    assert status == 200, body
    status, body = seller.call("owner", "POST", "/objects/action_counter_void",
                               {"order_line_id": bags["id"], "reason_code": "customer_error"})
    assert status == 409 and body["sent_to"] == [buyer.domain], body
    assert "credit note" in body["error"]
    assert get(seller, "order_lines", bags["id"])["quantity"] == "10"
    assert get(seller, "invoices", invoice["id"])["total_cents"] == "20300"
