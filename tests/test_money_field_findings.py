"""Findings from simulations run with permission enforcement on: ordinary
signed-in users could write money and access fields on rows they own or on
shared rows.

Every test here calls the app the way such a user would -- the real ASGI app
in this process, enforcement ON, scripts/try_package.py's Sandbox -- because
the in-process tests call the reactions that legitimately write these fields
and so could never see who else could. The fixes are declarations (field
permissions, rules, retractions); the tests assert both halves: the person
who must not is refused, and the staff role or reaction who must still can.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


def _fragment(package):
    return json.loads((ROOT / "packages" / package / "permissions/rules.json").read_text())


def _retracted(package):
    return [{k: v for k, v in rule.items() if k != "reason"}
            for rule in _fragment(package).get("retracted", [])]


# -- 1. app-invoices: the payer owns the invoice ------------------------------

@pytest.fixture()
def billing_desk():
    with Sandbox(["app-invoices"]) as box:
        box.add_user("cust")
        box.add_user("maria", roles=["manager"])
        status, body = box.call("admin", "POST", "/collections/invoices/records",
                                {"number": "INV-1", "customer_name": "Cust",
                                 "status": "sent", "owner_id": "cust"})
        assert status == 201
        invoice = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/invoice_lines/records",
                                {"invoice_id": invoice, "description": "work",
                                 "quantity": "1", "unit_price_cents": "5000",
                                 "owner_id": "cust"})
        assert status == 201
        box.invoice, box.line = invoice, body["record"]["id"]
        yield box


def test_the_customer_who_owns_an_invoice_cannot_mark_it_paid(billing_desk):
    """Checkout and the subscription biller make the CUSTOMER the invoice's
    owner. PUT status=paid answered 200: dunning stopped with the balance
    unchanged, and app-shop's fulfillment ships on status=paid."""
    box = billing_desk
    for change in ({"status": "paid"}, {"status": "void"}, {"total_cents": "0"},
                   {"due_date": "2099-01-01"}, {"doc_type": "quote"},
                   {"dunning_level": "9"}, {"paid_at": "2026-01-01T00:00:00Z"}):
        status, body = box.call("cust", "PUT",
                                f"/collections/invoices/records/{box.invoice}", change)
        assert status == 403, (change, body)
    status, body = box.call("admin", "GET", f"/collections/invoices/records/{box.invoice}")
    assert body["record"]["status"] == "sent"


def test_the_customer_cannot_reprice_or_delete_what_they_were_billed(billing_desk):
    """A line's price restates the bill once the totals handler runs; deleting
    the invoice or a line erases it."""
    box = billing_desk
    status, _ = box.call("cust", "PUT", f"/collections/invoice_lines/records/{box.line}",
                         {"unit_price_cents": "0"})
    assert status == 403
    status, _ = box.call("cust", "POST", "/collections/invoice_lines/records",
                         {"invoice_id": box.invoice, "description": "credit",
                          "quantity": "1", "unit_price_cents": "-5000"})
    assert status == 403
    status, _ = box.call("cust", "DELETE", f"/collections/invoice_lines/records/{box.line}")
    assert status == 403
    status, _ = box.call("cust", "DELETE", f"/collections/invoices/records/{box.invoice}")
    assert status == 403
    status, body = box.call("cust", "GET", f"/collections/invoices/records/{box.invoice}")
    assert status == 200 and body["record"]["status"] == "sent"


def test_billing_staff_still_move_a_customers_invoice(billing_desk):
    """The staff role is the one that sends, settles and voids, on invoices
    owned by the customer (which the old owner_id transition guards refused)."""
    box = billing_desk
    status, body = box.call("maria", "PUT",
                            f"/collections/invoices/records/{box.invoice}",
                            {"status": "paid"})
    assert status == 200 and body["record"]["status"] == "paid", body
    status, body = box.call("maria", "PUT",
                            f"/collections/invoice_lines/records/{box.line}",
                            {"unit_price_cents": "4500"})
    assert status == 200, body


def test_the_withdrawn_invoice_grants_are_retracted():
    retracted = _retracted("app-invoices")
    for collection in ("invoices", "invoice_lines"):
        assert {"effect": "allow", "principal": "registered",
                "actions": ["create", "read", "update", "delete"],
                "collection": collection,
                "row_filter": {"owner_id": "$user_id"}} in retracted


# -- 2. app-payments: refunds are staff work ----------------------------------

@pytest.fixture()
def paid_customer():
    with Sandbox(["app-payments"]) as box:
        box.add_user("cust")
        box.add_user("maria", roles=["manager"])
        status, body = box.call("admin", "POST", "/collections/invoices/records",
                                {"number": "INV-1", "customer_name": "Cust",
                                 "status": "sent", "total_cents": "5000",
                                 "owner_id": "cust"})
        assert status == 201
        box.invoice = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/payments/records",
                                {"invoice_id": box.invoice, "amount_cents": "5000",
                                 "received_on": "2026-11-01", "owner_id": "cust"})
        assert status == 201, body
        box.payment = body["record"]["id"]
        yield box


def test_a_customer_cannot_refund_their_own_payment(paid_customer):
    """POST /collections/refunds as the payment's owner answered 201 and the
    books journalled it: money out, decided by the person receiving it.
    Customer-initiated refunds go through returns and disputes, which a
    member of staff decides."""
    box = paid_customer
    status, body = box.call("cust", "POST", "/collections/refunds/records",
                            {"payment_id": box.payment, "amount_cents": "5000",
                             "refunded_on": "2026-11-02"})
    assert status == 403, body
    status, body = box.call("admin", "GET",
                            f"/collections/refunds/records?payment_id={box.payment}")
    assert body["records"] == []


def test_staff_refund_and_the_customer_reads_it(paid_customer):
    box = paid_customer
    status, body = box.call("maria", "POST", "/collections/refunds/records",
                            {"payment_id": box.payment, "amount_cents": "2000",
                             "refunded_on": "2026-11-02", "owner_id": "maria"})
    assert status == 201, body
    refund = body["record"]["id"]
    # the customer's refund rows are theirs to read, never to edit
    status, body = box.call("admin", "PUT", f"/collections/refunds/records/{refund}",
                            {"owner_id": "cust"})
    assert status == 200, body
    status, body = box.call("cust", "GET", f"/collections/refunds/records/{refund}")
    assert status == 200 and body["record"]["amount_cents"] == "2000"
    status, body = box.call("cust", "PUT", f"/collections/refunds/records/{refund}",
                            {"reason": "changed my mind"})
    assert status == 403, body


def test_the_withdrawn_refund_grant_is_retracted():
    retracted = _retracted("app-payments")
    assert {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update"], "collection": "refunds",
            "row_filter": {"owner_id": "$user_id"}} in retracted
