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
    # The totals the handlers would stamp (they are off on these boxes).
    total = sum(int(float(q) * p) for _, q, _, p in lines)
    with seller.active():
        for collection, row in (("orders", order), ("invoices", invoice)):
            object_records.update_collection_record(
                collection, row["id"], {"subtotal_cents": str(total), "total_cents": str(total)},
                base_dir=seller.data_dir)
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


def only(rows, **where):
    found = [r for r in rows if all(r.get(k) == v for k, v in where.items())]
    assert len(found) == 1, (where, rows)
    return found[0]


def sent_and_delivered(sender, collection, record_id, **extra):
    status, body = sender.send(collection, record_id, **extra)
    assert status == 200, body
    assert sender.deliver()["delivered"] == 1, sender.records("exchange_outbox")
    return body["document_id"]


def bill_for(buyer, document_id):
    row = only(buyer.records("exchange_inbox"), document_id=document_id)
    assert row["mapping_status"] == "mapped", row["mapping_reason"]
    return get(buyer, "supplier_bills", row["mapped_record_id"])


def pay_sixty_percent(buyer, seller, bill, invoice):
    """Brewly pays 224.40 of the 374.00 and BeanCo confirms it in the bank."""
    status, body = buyer.call("owner", "PUT", f"/collections/supplier_bills/records/{bill['id']}",
                              {"status": "approved"})
    assert status == 200, body
    payment = create(buyer, "supplier_payments", {"supplier_name": "BeanCo",
                                                  "supplier_domain": seller.domain,
                                                  "currency": "EUR", "paid_on": "2026-12-20",
                                                  "payment_reference": "RF18"})
    create(buyer, "supplier_payment_lines", {"payment_id": payment["id"], "bill_id": bill["id"],
                                             "amount_cents": 22440})
    doc = sent_and_delivered(buyer, "supplier_payments", payment["id"])
    row = only(seller.records("exchange_inbox"), document_id=doc)
    status, body = seller.call("owner", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": row["id"], "received_on": "2026-12-21"})
    assert status == 200, body
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "14960"


def test_a_credit_note_issued_at_the_counter_nets_like_one_sent_through_the_exchange(trade):
    """The phase 1 numbers, with the credit issued the counter's way: BeanCo
    invoices 374.00 (beans, and the bag they came in), Brewly pays 60%, and
    the bag arrives damaged. A person at BeanCo gives the bag back with
    action_counter_correct -- citing the line, with a reason code, approved
    -- and then sends that credit note to Brewly.

    There is one credit-note model: the counter's credit note is applied in
    the act that issues it (an invoice_credits row, source counter), so
    BeanCo's invoice owes 131.10 before anything is sent; sending it applies
    nothing twice and carries the line with ref_line_id naming the credited
    invoice line; and Brewly's box ends at 131.10 too."""
    network, buyer, seller = trade
    order, invoice, [(beans, beans_billed), (bag, bag_billed)] = sale(
        seller, buyer, "INV-400", [("Yirgacheffe beans", "10", "KGM", 3555),
                                   ("Bag", "1", "XBG", 1850)])
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
    assert get(seller, "invoices", invoice["id"])["total_cents"] == "37400"
    bill = bill_for(buyer, inv_doc)
    pay_sixty_percent(buyer, seller, bill, invoice)

    # The bag, cited, with a reason; the owner approves their own correction.
    status, body = seller.call("owner", "POST", "/objects/action_counter_correct",
                               {"order_line_id": bag["id"], "quantity": "1",
                                "reason_code": "quality", "settle": "credit_note"})
    assert status == 200, body
    assert body["amount_cents"] == 1850 and body["approved_by"] == "owner"
    note = get(seller, "invoices", body["credit_note_id"])
    assert (note["doc_type"], note["credits_invoice_id"], note["reason_code"]) == (
        "credit_note", invoice["id"], "quality")
    [credit_line] = [l for l in seller.records("invoice_lines") if l["invoice_id"] == note["id"]]
    assert (credit_line["order_line_id"], credit_line["credits_line_id"]) == (
        bag["id"], bag_billed["id"])

    # Applied as it was issued, exactly as the exchange applies one it sends.
    [applied] = seller.records("invoice_credits")
    assert (applied["credit_note_id"], applied["invoice_id"], applied["amount_cents"],
            applied["source"]) == (note["id"], invoice["id"], "1850", "counter")
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "13110"
    assert get(seller, "invoices", note["id"])["balance_due_cents"] == "0"
    assert get(seller, "invoices", invoice["id"])["amount_paid_cents"] == "22440", \
        "a credit is not a payment"

    # Sent: the line says which invoice line it gives back; nothing applies twice.
    cn_doc = sent_and_delivered(seller, "invoices", note["id"])
    import json
    [sent] = [r for r in seller.records("exchange_outbox") if r["document_id"] == cn_doc]
    envelope = json.loads(sent["envelope"])["envelope"]
    assert envelope["type"] == "credit_note"
    assert {"id": inv_doc, "type": "invoice"} in envelope["refs"]
    [line] = envelope["body"]["lines"]
    assert (line["ref_line_id"], line["quantity"], line["unit_code"],
            line["line_extension_minor"]) == (bag_billed["id"], "1", "XBG", 1850)
    assert len(seller.records("invoice_credits")) == 1

    # Both books agree, to the cent.
    credit_bill = bill_for(buyer, cn_doc)
    assert (credit_bill["doc_type"], credit_bill["outstanding_cents"]) == ("credit_note", "0")
    bill = get(buyer, "supplier_bills", bill["id"])
    seller_invoice = get(seller, "invoices", invoice["id"])
    assert seller_invoice["balance_due_cents"] == bill["outstanding_cents"] == "13110"
    receivable = sum(int(i["balance_due_cents"]) for i in seller.records("invoices"))
    payable = sum(int(b["outstanding_cents"]) for b in buyer.records("supplier_bills"))
    assert receivable == payable == 13110

    # And the bag cannot be given back again, by credit note or refund.
    for settle in ("credit_note", "refund"):
        status, body = seller.call("owner", "POST", "/objects/action_counter_correct",
                                   {"order_line_id": bag["id"], "quantity": "1",
                                    "reason_code": "quality", "settle": settle})
        assert status == 409, (settle, body)


def test_a_hand_made_credit_note_citing_the_line_meets_the_same_ceiling(trade):
    """A credit note made by hand cites the order line the same way the
    counter's does, so the never-more-than-sold rule counts it: the counter
    cannot then give the same unit back again."""
    network, buyer, seller = trade
    order, invoice, [(beans, beans_billed)] = sale(
        seller, buyer, "INV-401", [("Beans", "2", "KGM", 2000)])
    status, body = seller.call("owner", "POST", "/collections/payments/records",
                               {"invoice_id": invoice["id"], "amount_cents": "4000",
                                "method": "cash", "received_on": "2026-12-04"})
    assert status == 201, body
    note = create(seller, "invoices", {"doc_type": "credit_note", "number": "CN-401",
                                       "customer_name": "Brewly", "currency": "EUR",
                                       "issue_date": "2026-12-05", "status": "sent",
                                       "credits_invoice_id": invoice["id"]})
    stamp(seller, "invoice_lines", {"invoice_id": note["id"], "order_line_id": beans["id"],
                                    "credits_line_id": beans_billed["id"],
                                    "description": "Credit: Beans", "quantity": "2",
                                    "unit_code": "KGM", "unit_price_cents": "2000",
                                    "owner_id": "owner"})
    status, body = seller.call("owner", "POST", "/objects/action_counter_correct",
                               {"order_line_id": beans["id"], "quantity": "1",
                                "reason_code": "quality", "settle": "credit_note"})
    assert status == 409 and "already corrected" in body["error"], body
