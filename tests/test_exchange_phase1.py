"""Box-to-box exchange, phase 1: what the two-company simulation found missing.

A Haiku simulation ran phase 0 as two real businesses -- BeanCo Roasters
(supplier) and Brewly (a café buying from it) -- and found six gaps. Each
test here replays one of them between two boxes in one process
(tests/exchange_harness.py) and checks the result on BOTH boxes, because the
point of the exchange is that the two sets of books agree without anybody
retyping or reconciling them by hand.
"""

from __future__ import annotations

import pytest

import object_exchange as ex
from exchange_harness import connect, two_companies

PACKAGES = ["app-orders", "app-invoices", "app-payments", "app-bills", "app-receiving",
            "app-catalog"]


def create(box, collection, record, user="owner", expect=201):
    status, body = box.call(user, "POST", f"/collections/{collection}/records", record)
    assert status == expect, (collection, status, body)
    return body.get("record", body)


def put(box, collection, record_id, changes, user="owner", expect=200):
    status, body = box.call(user, "PUT", f"/collections/{collection}/records/{record_id}", changes)
    assert status == expect, (collection, status, body)
    return body


def get(box, collection, record_id):
    status, body = box.call("admin", "GET", f"/collections/{collection}/records/{record_id}")
    assert status == 200, body
    return body.get("record", body)


def only(rows, **where):
    found = [r for r in rows if all(r.get(k) == v for k, v in where.items())]
    assert len(found) == 1, (where, rows)
    return found[0]


def lines_of(box, collection, fk, parent_id):
    return [r for r in box.records(collection) if r.get(fk) == parent_id]


def sent_and_delivered(sender, collection, record_id, **extra):
    status, body = sender.send(collection, record_id, **extra)
    assert status == 200, body
    result = sender.deliver()
    assert result["delivered"] == 1, (result, sender.records("exchange_outbox"))
    return body["document_id"]


@pytest.fixture
def trade():
    with two_companies(PACKAGES, buyer="brewly.example", seller="beanco.example") as (
            network, buyer, seller):
        connect(buyer, seller)
        yield network, buyer, seller


# --- 3. units --------------------------------------------------------------------------

def test_ten_kilograms_and_ten_bags_arrive_distinguishable(trade):
    """Phase 0 sent every line as C62 ("one"): Brewly ordered 10 kg of
    beans and 10 paper bags and BeanCo's box received two lines of "10".
    Now a line carries its unit as a UN/ECE Rec 20 code -- the line's own,
    or its product's free-text unit coded -- quantities may be decimal, and
    both survive to the seller's order and back on the buyer's bill."""
    network, buyer, seller = trade
    beans = create(buyer, "products", {"name": "Yirgacheffe beans", "unit": "kg"})
    bags = create(buyer, "products", {"name": "Paper bags", "unit": "Bags"})
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-77",
                                     "customer_name": "BeanCo", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    for product, quantity, price in ((beans, "10.5", 2400), (bags, "10", 35)):
        create(buyer, "order_lines", {"order_id": order["id"], "product_id": product["id"],
                                      "description": product["name"], "quantity": quantity,
                                      "unit_price_cents": price})
    create(buyer, "order_lines", {"order_id": order["id"], "description": "Oat milk",
                                  "quantity": "6", "unit_code": "LTR", "unit_price_cents": 210})
    doc = sent_and_delivered(buyer, "orders", order["id"], partner=seller.domain)

    # The signed document says what each quantity counts.
    [sent] = buyer.records("exchange_outbox")
    import json
    lines = json.loads(sent["envelope"])["envelope"]["body"]["lines"]
    assert sorted((l["description"], l["quantity"], l["unit_code"]) for l in lines) == [
        ("Oat milk", "6", "LTR"), ("Paper bags", "10", "XBG"), ("Yirgacheffe beans", "10.5", "KGM")]

    # The seller's draft order has the same quantities in the same units.
    inbox = only(seller.records("exchange_inbox"), document_id=doc)
    assert inbox["mapping_status"] == "mapped", inbox["mapping_reason"]
    sale_lines = lines_of(seller, "order_lines", "order_id", inbox["mapped_record_id"])
    assert sorted((l["description"], l["quantity"], l["unit_code"]) for l in sale_lines) == [
        ("Oat milk", "6", "LTR"), ("Paper bags", "10", "XBG"), ("Yirgacheffe beans", "10.5", "KGM")]
    assert get(seller, "orders", inbox["mapped_record_id"])["total_cents"] == str(
        25200 + 350 + 1260)

    # And they come back on the invoice as the buyer's bill lines.
    invoice = create(seller, "invoices", {"number": "INV-9", "customer_name": "Brewly",
                                          "currency": "EUR", "issue_date": "2026-12-03",
                                          "source_order_id": inbox["mapped_record_id"]})
    for line in sale_lines:
        create(seller, "invoice_lines", {"invoice_id": invoice["id"],
                                         "description": line["description"],
                                         "quantity": line["quantity"],
                                         "unit_code": line["unit_code"],
                                         "unit_price_cents": line["unit_price_cents"]})
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"])
    bill_id = only(buyer.records("exchange_inbox"), document_id=inv_doc)["mapped_record_id"]
    bill_lines = lines_of(buyer, "supplier_bill_lines", "bill_id", bill_id)
    assert sorted((l["description"], l["quantity"], l["unit_code"]) for l in bill_lines) == [
        ("Oat milk", "6", "LTR"), ("Paper bags", "10", "XBG"), ("Yirgacheffe beans", "10.5", "KGM")]


def test_a_unit_nobody_can_code_is_refused_not_sent_as_one(trade):
    """A product sold by "bunch" has no Rec 20 code this box knows. Sending
    it as C62 is exactly the silent mistake units exist to prevent, so the
    send is refused naming the line and the fix, and nothing is queued."""
    network, buyer, seller = trade
    herbs = create(buyer, "products", {"name": "Mint", "unit": "bunch"})
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-78",
                                     "customer_name": "BeanCo", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    create(buyer, "order_lines", {"order_id": order["id"], "product_id": herbs["id"],
                                  "description": "Mint", "quantity": "3",
                                  "unit_price_cents": 150})
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 409 and body["code"] == "unknown_unit", body
    assert "bunch" in body["error"] and "unit_code" in body["error"]
    assert buyer.records("exchange_outbox") == []
    put(buyer, "order_lines", lines_of(buyer, "order_lines", "order_id", order["id"])[0]["id"],
        {"unit_code": "H87"})
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 200, body


def test_unit_words_map_to_rec20_codes():
    assert [ex.unit_code_for(w) for w in ("kg", "Kilograms", "KGM", "bags", "each", "l",
                                          "hours", "pcs", "box", "")] == \
        ["KGM", "KGM", "KGM", "XBG", "EA", "LTR", "HUR", "H87", "XBX", None]
    assert ex.unit_code_for("bunch") is None
    assert all(ex.valid_unit_code(code) for code in ex.UNIT_NAMES)
