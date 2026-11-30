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


# --- 1 and 2. part payments and credit notes that net -----------------------------------

def invoice_for(seller, buyer, number, lines, *, doc_type="invoice", **extra):
    """An invoice (or credit note) the seller raises, its totals never
    stamped by hand: the totals handlers are off on these boxes, and sending
    stamps what they would have."""
    invoice = create(seller, "invoices", {"doc_type": doc_type, "number": number,
                                          "customer_name": "Brewly", "currency": "EUR",
                                          "issue_date": "2026-12-03", "due_date": "2027-01-02",
                                          **extra})
    for description, quantity, unit, price in lines:
        create(seller, "invoice_lines", {"invoice_id": invoice["id"], "description": description,
                                         "quantity": quantity, "unit_code": unit,
                                         "unit_price_cents": price})
    return invoice


def bill_for(buyer, document_id):
    row = only(buyer.records("exchange_inbox"), document_id=document_id)
    assert row["mapping_status"] == "mapped", row["mapping_reason"]
    return get(buyer, "supplier_bills", row["mapped_record_id"])


def pay(buyer, seller, paid_on, reference, amounts):
    """The buyer records one payment over several bills and tells the seller."""
    payment = create(buyer, "supplier_payments", {"supplier_name": "BeanCo",
                                                  "supplier_domain": seller.domain,
                                                  "currency": "EUR", "paid_on": paid_on,
                                                  "payment_reference": reference})
    for bill_id, amount in amounts:
        create(buyer, "supplier_payment_lines", {"payment_id": payment["id"], "bill_id": bill_id,
                                                 "amount_cents": amount})
    doc = sent_and_delivered(buyer, "supplier_payments", payment["id"])
    return payment, doc


def awaiting(seller, document_id):
    row = only(seller.records("exchange_inbox"), document_id=document_id)
    assert row["mapping_status"] == "awaiting_confirmation", row["mapping_reason"]
    return row


def confirm(seller, document_id, user="owner"):
    row = awaiting(seller, document_id)
    return row, seller.call(user, "POST", "/objects/action_exchange_confirm_remittance",
                            {"inbox_id": row["id"], "received_on": "2026-12-21"})


def test_a_sixty_percent_payment_and_a_credit_note_leave_both_books_owing_the_same(trade):
    """The simulation's numbers: BeanCo invoices 374.00, Brewly pays 60%
    (224.40), BeanCo credits 18.50 for a damaged bag. Phase 0 could express
    neither the part payment (a remittance always paid the whole bill) nor
    the credit (it reduced nobody's balance, and BeanCo showed it as 18.50
    DUE). Both boxes must now say 131.10 is outstanding, exactly."""
    network, buyer, seller = trade
    invoice = invoice_for(seller, buyer, "INV-100", [("Yirgacheffe beans", "10", "KGM", 3740)])
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
    assert get(seller, "invoices", invoice["id"])["total_cents"] == "37400", "stamped on send"
    bill = bill_for(buyer, inv_doc)
    assert (bill["total_cents"], bill["outstanding_cents"]) == ("37400", "37400")
    put(buyer, "supplier_bills", bill["id"], {"status": "approved"})

    # 60% is paid and the remittance says exactly that.
    payment, rem_doc = pay(buyer, seller, "2026-12-20", "RF18539007547034", [(bill["id"], 22440)])
    bill = get(buyer, "supplier_bills", bill["id"])
    assert (bill["paid_cents"], bill["outstanding_cents"]) == ("22440", "14960")
    import json
    [sent] = [r for r in buyer.records("exchange_outbox") if r["document_id"] == rem_doc]
    body = json.loads(sent["envelope"])["envelope"]["body"]
    assert body["paid_minor"] == 22440 and body["settles"] == [
        {"document_id": inv_doc, "number": "INV-100", "amount_minor": 22440}]

    # The supplier was told: the payment is now a fact, frozen, and cannot grow.
    assert get(buyer, "supplier_payments", payment["id"])["remitted"] == "true"
    put(buyer, "supplier_payments", payment["id"], {"paid_on": "2026-12-19"}, expect=403)
    put(buyer, "supplier_payments", payment["id"], {"paid_on": "2026-12-19"}, user="admin",
        expect=409)
    create(buyer, "supplier_payment_lines", {"payment_id": payment["id"], "bill_id": bill["id"],
                                             "amount_cents": 1}, expect=403)

    # At the seller it is a part payment, recorded at exactly that amount
    # once a person has seen it in the bank.
    row = awaiting(seller, rem_doc)
    assert "part payment" in row["mapping_reason"] and "14960 left" in row["mapping_reason"]
    assert seller.records("payments") == [], "a remittance is a claim until the bank shows it"
    row, (status, answer) = confirm(seller, rem_doc)
    assert status == 200, answer
    [payment_row] = seller.records("payments")
    assert payment_row["amount_cents"] == "22440"
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "14960"

    # A damaged bag: the seller credits 18.50 against that invoice.
    credit = invoice_for(seller, buyer, "CN-7", [("Damaged bag", "1", "XBG", 1850)],
                         doc_type="credit_note", credits_invoice_id=invoice["id"])
    cn_doc = sent_and_delivered(seller, "invoices", credit["id"])
    seller_invoice = get(seller, "invoices", invoice["id"])
    seller_credit = get(seller, "invoices", credit["id"])
    assert seller_invoice["credited_cents"] == "1850"
    assert seller_credit["balance_due_cents"] == "0", "a credit note is not money the customer owes"
    assert seller_invoice["amount_paid_cents"] == "22440", "a credit is not a payment"
    [applied] = seller.records("invoice_credits")
    assert (applied["credit_note_id"], applied["invoice_id"], applied["amount_cents"],
            applied["source"]) == (credit["id"], invoice["id"], "1850", "exchange")

    credit_bill = bill_for(buyer, cn_doc)
    assert (credit_bill["doc_type"], credit_bill["outstanding_cents"]) == ("credit_note", "0")
    bill = get(buyer, "supplier_bills", bill["id"])
    assert bill["credited_cents"] == "1850"

    # Both books agree, to the cent.
    assert seller_invoice["balance_due_cents"] == bill["outstanding_cents"] == "13110"
    receivable = sum(int(i["balance_due_cents"]) for i in seller.records("invoices"))
    payable = sum(int(b["outstanding_cents"]) for b in buyer.records("supplier_bills"))
    assert receivable == payable == 13110


def test_one_payment_settles_several_bills_and_nothing_pays_more_than_is_owed(trade):
    network, buyer, seller = trade
    first = invoice_for(seller, buyer, "INV-1", [("Beans", "10", "KGM", 2000)])
    second = invoice_for(seller, buyer, "INV-2", [("Bags", "100", "XBG", 30)])
    bills = []
    for invoice in (first, second):
        doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
        bill = bill_for(buyer, doc)
        put(buyer, "supplier_bills", bill["id"], {"status": "approved"})
        bills.append(bill)

    # Paying more than a bill owes is refused before anything is sent.
    over = create(buyer, "supplier_payments", {"supplier_name": "BeanCo",
                                               "supplier_domain": seller.domain,
                                               "currency": "EUR", "paid_on": "2026-12-20"})
    create(buyer, "supplier_payment_lines", {"payment_id": over["id"], "bill_id": bills[1]["id"],
                                             "amount_cents": 3001})
    status, body = buyer.send("supplier_payments", over["id"])
    assert status == 409 and body["code"] == "overpaid", body
    status, body = buyer.call("owner", "DELETE", "/collections/supplier_payments/records/"
                                                 + over["id"])
    for line in lines_of(buyer, "supplier_payment_lines", "payment_id", over["id"]):
        buyer.call("owner", "DELETE", f"/collections/supplier_payment_lines/records/{line['id']}")

    # A bill is still paid from the payment, not marked paid and sent.
    status, body = buyer.send("supplier_bills", bills[0]["id"])
    assert status == 409 and body["code"] == "send_the_payment", body

    _, doc = pay(buyer, seller, "2026-12-20", "RF71", [(bills[0]["id"], 20000),
                                                        (bills[1]["id"], 1000)])
    row, (status, answer) = confirm(seller, doc)
    assert status == 200, answer
    paid = sorted((p["invoice_id"], p["amount_cents"]) for p in seller.records("payments"))
    assert paid == sorted([(first["id"], "20000"), (second["id"], "1000")])
    assert get(seller, "invoices", first["id"])["balance_due_cents"] == "0"
    assert get(seller, "invoices", second["id"])["balance_due_cents"] == "2000"
    assert get(buyer, "supplier_bills", bills[1]["id"])["outstanding_cents"] == "2000"


def test_a_remittance_for_more_than_an_invoice_owes_after_credits_is_not_recorded(trade):
    """The payments hook's ceiling knows payments and refunds, not credit
    notes. A remittance (from another engine, or a buyer whose box missed the
    credit) for the full invoice after a credit would pass it; confirming
    refuses it, naming what is owed, and records nothing."""
    from test_exchange_protocol import post, wire_from
    network, buyer, seller = trade
    invoice = invoice_for(seller, buyer, "INV-5", [("Beans", "1", "KGM", 10000)])
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
    credit = invoice_for(seller, buyer, "CN-5", [("Short weight", "1", "C62", 500)],
                         doc_type="credit_note", credits_invoice_id=invoice["id"])
    sent_and_delivered(seller, "invoices", credit["id"])
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "9500"
    envelope = ex.new_envelope(doc_id="doc-rem-full", doc_type="remittance", sender=buyer.domain,
                               recipient=seller.domain, refs=[{"id": inv_doc, "type": "invoice"}],
                               body={"currency": "EUR", "paid_minor": 10000,
                                     "paid_on": "2026-12-20",
                                     "settles": [{"document_id": inv_doc, "amount_minor": 10000}]})
    status, answer = post(network, seller, wire_from(buyer, envelope))
    assert status == 200, answer
    row, (status, answer) = confirm(seller, "doc-rem-full")
    assert status == 409 and answer["code"] == "more_than_owed", answer
    assert "9500" in answer["error"] and seller.records("payments") == []


def test_a_credit_note_for_an_invoice_we_hold_no_bill_for_stands_on_account(trade):
    network, buyer, seller = trade
    credit = invoice_for(seller, buyer, "CN-9", [("Goodwill", "1", "C62", 700)],
                         doc_type="credit_note")
    doc = sent_and_delivered(seller, "invoices", credit["id"], partner=buyer.domain)
    credit_bill = bill_for(buyer, doc)
    assert (credit_bill["outstanding_cents"], credit_bill["credit_unapplied_cents"]) == ("0", "700")
    assert "on account" in only(buyer.records("exchange_inbox"),
                                document_id=doc)["mapping_reason"]
    assert get(seller, "invoices", credit["id"])["balance_due_cents"] == "0"
    [applied] = seller.records("invoice_credits")
    assert applied["invoice_id"] == "" and applied["amount_cents"] == "700"


# --- 4. line-by-line confirmations ------------------------------------------------------

def brewly_order(buyer, seller, number="PO-200"):
    """Brewly's purchase order: 10 kg of beans, 10 bags, 6 litres of oat milk."""
    order = create(buyer, "orders", {"doc_type": "purchase", "number": number,
                                     "customer_name": "BeanCo", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    lines = {}
    for description, quantity, unit, price in (("Yirgacheffe beans", "10", "KGM", 2400),
                                               ("Paper bags", "10", "XBG", 35),
                                               ("Oat milk", "6", "LTR", 210)):
        lines[description] = create(buyer, "order_lines", {
            "order_id": order["id"], "description": description, "quantity": quantity,
            "unit_code": unit, "unit_price_cents": price})
    doc = sent_and_delivered(buyer, "orders", order["id"], partner=seller.domain)
    inbox = only(seller.records("exchange_inbox"), document_id=doc)
    return order, lines, inbox["mapped_record_id"]


def amend(seller, sale_id):
    """BeanCo can ship 8 kg, not 10; bags went up to 40c; no oat milk; and it
    adds a free-ish sample. Then it stamps the totals itself, as a box with
    the totals handlers off must."""
    sale_lines = {l["description"]: l for l in lines_of(seller, "order_lines", "order_id", sale_id)}
    put(seller, "order_lines", sale_lines["Yirgacheffe beans"]["id"], {"quantity": "8"})
    put(seller, "order_lines", sale_lines["Paper bags"]["id"], {"unit_price_cents": 40})
    status, body = seller.call("owner", "DELETE",
                               f"/collections/order_lines/records/{sale_lines['Oat milk']['id']}")
    assert status in (200, 204), body
    create(seller, "order_lines", {"order_id": sale_id, "description": "Decaf sample",
                                   "quantity": "1", "unit_code": "XBG", "unit_price_cents": 500})
    total = 8 * 2400 + 10 * 40 + 500
    put(seller, "orders", sale_id, {"subtotal_cents": total, "total_cents": total})
    return total


def test_a_confirmation_is_compared_line_by_line_and_accepting_it_is_a_recorded_change(trade):
    """Phase 0 compared a confirmation on its answer and total only, and a
    flagged difference had no way to be resolved. Now each line is
    answered and compared -- quantity, unit, price, rejected, added -- every
    difference is listed, and a person accepts (our order becomes what was
    confirmed, each write under their name) or rejects it."""
    import json
    import object_record_changes
    network, buyer, seller = trade
    order, lines, sale_id = brewly_order(buyer, seller)
    total = amend(seller, sale_id)

    # The seller cannot call a changed order "accepted": the lines say amended.
    status, body = seller.send("orders", sale_id, response="accepted")
    assert status == 409 and body["code"] == "response_disagrees" and body["derived"] == "amended"
    conf_doc = sent_and_delivered(seller, "orders", sale_id)
    [sent] = [r for r in seller.records("exchange_outbox") if r["document_id"] == conf_doc]
    sent_body = json.loads(sent["envelope"])["envelope"]["body"]
    assert sent_body["response"] == "amended"
    assert sorted((l["description"], l["line_status"]) for l in sent_body["lines"]) == [
        ("Decaf sample", "added"), ("Oat milk", "rejected"), ("Paper bags", "changed"),
        ("Yirgacheffe beans", "changed")]

    # The buyer sees every difference, and its order is untouched.
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert row["mapping_status"] == "needs_attention"
    reason = row["mapping_reason"]
    for words in ("line 'Yirgacheffe beans': quantity 10 -> 8",
                  "line 'Paper bags': unit price 35 -> 40", "line 'Oat milk' rejected",
                  "line 'Decaf sample' added: 1 XBG at 500"):
        assert words in reason, (words, reason)
    assert get(buyer, "orders", order["id"])["total_cents"] == str(24000 + 350 + 1260)

    # A customer account cannot decide; staff can.
    status, body = buyer.call("clerk", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": row["id"], "decision": "accept"})
    assert status == 403, body
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": row["id"], "decision": "accept"})
    assert status == 200, body

    ours = {l["description"]: l for l in lines_of(buyer, "order_lines", "order_id", order["id"])}
    assert (ours["Yirgacheffe beans"]["quantity"], ours["Paper bags"]["unit_price_cents"],
            ours["Oat milk"]["quantity"]) == ("8", "40", "0")
    assert (ours["Decaf sample"]["quantity"], ours["Decaf sample"]["unit_code"]) == ("1", "XBG")
    assert get(buyer, "orders", order["id"])["total_cents"] == str(total), \
        "both companies' orders now say the same"
    with buyer.active():
        change = object_record_changes.latest_record_change(
            "order_lines", lines["Yirgacheffe beans"]["id"], base_dir=str(buyer.data_dir))
    assert "exchange-accept:owner" in json.dumps(change), change
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert (row["mapping_status"], row["resolution"], row["resolved_by"]) == \
        ("mapped", "accepted", "owner")
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": row["id"], "decision": "accept"})
    assert status == 409, "decided once"


def test_rejecting_an_amended_confirmation_leaves_our_order_alone(trade):
    network, buyer, seller = trade
    order, lines, sale_id = brewly_order(buyer, seller, "PO-201")
    amend(seller, sale_id)
    conf_doc = sent_and_delivered(seller, "orders", sale_id)
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    before = sorted((l["description"], l["quantity"], l["unit_price_cents"])
                    for l in lines_of(buyer, "order_lines", "order_id", order["id"]))
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": row["id"], "decision": "reject",
                               "note": "we need the full 10 kg"})
    assert status == 200, body
    after = sorted((l["description"], l["quantity"], l["unit_price_cents"])
                   for l in lines_of(buyer, "order_lines", "order_id", order["id"]))
    assert after == before
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert row["resolution"] == "rejected" and "we need the full 10 kg" in row["mapping_reason"]


def test_a_confirmation_as_ordered_maps_cleanly_line_by_line(trade):
    network, buyer, seller = trade
    order, lines, sale_id = brewly_order(buyer, seller, "PO-202")
    conf_doc = sent_and_delivered(seller, "orders", sale_id)
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert row["mapping_status"] == "mapped" and "as ordered" in row["mapping_reason"]
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": row["id"], "decision": "accept"})
    assert status == 409, "nothing to decide"


# --- 5. disconnect notices and refusals ------------------------------------------------

def partner_row(box, domain):
    return only(box.records("trading_partners"), domain=domain)


def test_disconnecting_tells_the_other_side_which_stops_sending(trade):
    """Phase 0: BeanCo disconnected Brewly and Brewly's box still showed it
    connected and kept sending. Now the other box gets a signed notice and
    records the partner as disconnected by them, with the reason."""
    network, buyer, seller = trade
    status, body = seller.admin("disconnect", partner_id=partner_row(seller, buyer.domain)["id"],
                                reason="account closed")
    assert status == 200 and body["notified"] is True, body
    theirs = partner_row(buyer, seller.domain)
    assert (theirs["status"], theirs["disconnected_by"], theirs["disconnect_reason"]) == \
        ("disconnected", "them", "account closed")
    assert "ended the connection: account closed" in theirs["last_error"]
    assert partner_row(seller, buyer.domain)["disconnected_by"] == "us"
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-9",
                                     "customer_name": "BeanCo", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    create(buyer, "order_lines", {"order_id": order["id"], "description": "Beans",
                                  "quantity": "1", "unit_code": "KGM", "unit_price_cents": 100})
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 409 and body["code"] == "not_connected", body


def test_a_notice_that_cannot_be_delivered_still_disconnects_us(trade):
    network, buyer, seller = trade
    network.down.add(buyer.domain)
    status, body = seller.admin("disconnect", partner_id=partner_row(seller, buyer.domain)["id"])
    network.down.discard(buyer.domain)
    assert status == 200 and body["notified"] is False and "could not be told" in body["message"]
    assert partner_row(seller, buyer.domain)["status"] == "disconnected"
    assert partner_row(buyer, seller.domain)["status"] == "connected"


def test_a_notice_from_a_stranger_or_an_old_relationship_ends_nothing(trade):
    from test_exchange_protocol import post, wire_from
    network, buyer, seller = trade
    stale = ex.new_envelope(doc_id="end-old", doc_type="connection_end", sender=seller.domain,
                            recipient=buyer.domain, body={}, created_at="2020-01-01T00:00:00Z")
    status, answer = post(network, buyer, wire_from(seller, stale))
    assert status == 409 and answer["code"] == "stale_notice", answer
    assert partner_row(buyer, seller.domain)["status"] == "connected"


def test_a_document_the_partner_refuses_is_recorded_as_refused_with_its_signed_reason(trade):
    """A type the partner does not take is refused AFTER its box verified
    who sent it, so the answer is a signed refusal receipt. The sender
    keeps it, marks the outbox row refused (attention), and the order says
    so -- phase 0 left a dead row and the order looked sent."""
    network, buyer, seller = trade
    status, body = seller.admin("set_types", partner_id=partner_row(seller, buyer.domain)["id"],
                                receive_types=["remittance", "receipt"])
    assert status == 200, body
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-10",
                                     "customer_name": "BeanCo", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    create(buyer, "order_lines", {"order_id": order["id"], "description": "Beans",
                                  "quantity": "1", "unit_code": "KGM", "unit_price_cents": 100})
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 200, body
    result = buyer.deliver()
    assert result["delivered"] == 0
    [row] = buyer.records("exchange_outbox")
    assert row["status"] == "refused", row
    assert "does not accept purchase_order" in row["refusal_reason"]
    import json
    refusal = json.loads(row["refusal"])
    assert refusal["receipt"]["status"] == "refused" and refusal["receipt"]["code"] == "type_not_allowed"
    assert get(buyer, "orders", order["id"])["exchange_status"].startswith(
        f"Refused by {seller.domain}: ")
    status, counts = buyer.call("owner", "GET",
                                "/collections/exchange_outbox/records?status=refused")
    assert status == 200 and len(counts["records"]) == 1


def test_a_person_refusing_an_invoice_tells_the_seller_whose_invoice_then_says_so(trade):
    network, buyer, seller = trade
    invoice = invoice_for(seller, buyer, "INV-X", [("Beans", "5", "KGM", 2000)])
    doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
    inbox = only(buyer.records("exchange_inbox"), document_id=doc)
    status, body = buyer.call("clerk", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": inbox["id"], "decision": "refuse",
                               "note": "not our order"})
    assert status == 403, body
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": inbox["id"], "decision": "refuse"})
    assert status == 400, "a refusal says why"
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": inbox["id"], "decision": "refuse",
                               "note": "not our order"})
    assert status == 200, body

    # The buyer: decided, and the bill is disputed rather than waiting to be paid.
    inbox = only(buyer.records("exchange_inbox"), document_id=doc)
    assert (inbox["resolution"], inbox["resolved_by"]) == ("refused", "owner")
    assert get(buyer, "supplier_bills", inbox["mapped_record_id"])["status"] == "disputed"

    # The seller: the outbox row and the invoice both say so, with attention.
    [row] = [r for r in seller.records("exchange_outbox") if r["document_id"] == doc]
    assert row["status"] == "refused" and "not our order" in row["refusal_reason"]
    assert get(seller, "invoices", invoice["id"])["exchange_status"] == \
        f"Refused by {buyer.domain}: not our order (refused_by_person)"
    status, body = buyer.call("owner", "POST", "/objects/action_exchange_resolve",
                              {"inbox_id": inbox["id"], "decision": "refuse", "note": "again"})
    assert status == 409


def test_a_refusal_must_name_a_document_we_sent_that_partner(trade):
    from test_exchange_protocol import post, wire_from
    network, buyer, seller = trade
    forged = ex.new_envelope(doc_id="refusal-x", doc_type="document_refusal",
                             sender=buyer.domain, recipient=seller.domain,
                             body={"document_id": "doc-never-sent", "envelope_sha256": "0" * 64,
                                   "reason": "no"})
    status, answer = post(network, seller, wire_from(buyer, forged))
    assert status == 404 and answer["code"] == "unknown_document", answer


# --- 6. what a box needs to trade, said in plain words ---------------------------------

def checks_of(box, user="owner"):
    status, body = box.admin("check", user=user)
    assert status == 200, body
    return body, {c["id"]: c for c in body["checks"]}


def test_the_setup_check_says_what_a_box_needs_and_how_to_fix_it(monkeypatch):
    """The simulation's setup needed someone who knew the internals. The
    check names each thing -- the trading name, the key and where its backup
    is, the daemon, the totals reactions, who holds which role, partners,
    packages -- with the fix, and it changes nothing."""
    import importlib.util
    import pathlib
    with two_companies(PACKAGES, buyer="brewly.example", seller="beanco.example") as (
            network, buyer, seller):
        body, checks = checks_of(buyer)
        assert body["ready"] is False and checks["daemon"]["severity"] == "error"
        assert "object_daemon.py" in checks["daemon"]["fix"]
        assert checks["domain"]["ok"] and "brewly.example" in checks["domain"]["finding"]
        key = checks["key"]
        assert key["severity"] == "warning" and "exchange/private/" in key["finding"]
        assert "record_key_backup" in key["fix"]
        assert checks["totals"]["severity"] == "warning"
        assert "DBBASIC_ENABLE_CHANGE_DISPATCH" in checks["totals"]["fix"]
        assert checks["roles"]["ok"] and "owner" in checks["roles"]["finding"]
        assert checks["partners"]["severity"] == "warning" and "connect" in checks["partners"]["fix"]
        assert checks["packages"]["ok"], checks["packages"]

        status, answer = buyer.admin("check", user="clerk")
        assert status == 403, "the check is for whoever runs the box"

        # Each fix, made, turns its check green.
        status, answer = buyer.admin("record_key_backup", where="1Password, vault Ops")
        assert status == 200, answer
        (pathlib.Path(buyer.data_dir) / ".daemon_heartbeat").write_text("{}\n")
        monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
        connect(buyer, seller)
        body, checks = checks_of(buyer)
        assert checks["key"]["ok"] and "1Password, vault Ops" in checks["key"]["finding"]
        assert checks["daemon"]["ok"] and checks["totals"]["ok"] and checks["partners"]["ok"]
        if importlib.util.find_spec("croniter") is None:
            assert checks["scheduler"]["severity"] == "error"
        else:
            assert body["ready"] is True, body
