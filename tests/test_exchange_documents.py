"""Box-to-box exchange, the documents: what each one becomes on the other box.

The two-company simulation that motivated the exchange closed a purchase cycle
with every cross-company step retyped. This replays that cycle between two
boxes in one process (tests/exchange_harness.py) with nothing retyped: the
shop's purchase order becomes the supplier's draft sale order, the supplier's
confirmation is checked against the shop's order, its invoice becomes the
shop's supplier bill (never paid by anything but a person), the shop's
remittance waits at the supplier until somebody confirms the money against
the bank, a credit note points at the bill it credits, and the shop's goods
receipt lands against the supplier's order. Then what goes wrong: totals that
do not add up, a package that is not installed, and the limits of the
partner principal.
"""

from __future__ import annotations

import json

import pytest

import object_access
import object_packages
from exchange_harness import connect, two_companies

PACKAGES = ["app-orders", "app-invoices", "app-payments", "app-bills", "app-receiving"]


def create(box, collection, record, user="owner"):
    status, body = box.call(user, "POST", f"/collections/{collection}/records", record)
    assert status == 201, (collection, status, body)
    return body["record"]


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


def sent_and_delivered(sender, collection, record_id, **extra):
    status, body = sender.send(collection, record_id, **extra)
    assert status == 200, body
    result = sender.deliver()
    assert result["delivered"] == 1, (result, sender.records("exchange_outbox"))
    return body["document_id"]


def paid_and_remitted(buyer, seller, bill, reference=""):
    """A payment of the whole bill, recorded and sent as a remittance."""
    payment = create(buyer, "supplier_payments", {
        "supplier_name": bill["supplier_name"], "supplier_domain": seller.domain,
        "currency": bill["currency"], "paid_on": "2026-12-20", "payment_reference": reference})
    create(buyer, "supplier_payment_lines", {"payment_id": payment["id"], "bill_id": bill["id"],
                                             "amount_cents": bill["total_cents"]})
    return sent_and_delivered(buyer, "supplier_payments", payment["id"])


def purchase_order(buyer, seller):
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-1042",
                                     "customer_name": "Supplier Ltd", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    lines = [create(buyer, "order_lines", {"order_id": order["id"], "description": "Widget",
                                           "quantity": 12, "unit_price_cents": 1850}),
             create(buyer, "order_lines", {"order_id": order["id"], "description": "Gasket",
                                           "quantity": "2.5", "unit_price_cents": 400})]
    put(buyer, "orders", order["id"], {"subtotal_cents": 23200, "total_cents": 23200})
    doc = sent_and_delivered(buyer, "orders", order["id"], partner=seller.domain)
    return order, lines, doc


@pytest.fixture
def trade():
    with two_companies(PACKAGES) as (network, buyer, seller):
        connect(buyer, seller)
        yield network, buyer, seller


def test_the_purchase_cycle_crosses_with_nothing_retyped(trade):
    network, buyer, seller = trade

    # 1. The shop's purchase order becomes the supplier's draft sale order.
    po, po_lines, po_doc = purchase_order(buyer, seller)
    received = only(seller.records("exchange_inbox"), document_id=po_doc)
    assert received["mapping_status"] == "mapped", received["mapping_reason"]
    sale = get(seller, "orders", received["mapped_record_id"])
    assert (sale["doc_type"], sale["status"], sale["number"], sale["currency"]) == \
        ("sale", "draft", "PO-1042", "EUR")
    assert sale["customer_name"] == "Buyer Ltd" and sale["owner_id"] == "owner"
    assert sale["total_cents"] == "23200", "the writer stamped the totals itself"
    sale_lines = [l for l in seller.records("order_lines") if l["order_id"] == sale["id"]]
    assert sorted((l["description"], l["quantity"], l["unit_price_cents"]) for l in sale_lines) == \
        [("Gasket", "2.5", "400"), ("Widget", "12", "1850")]

    # 2. The supplier confirms; the shop checks it against its own order.
    conf_doc = sent_and_delivered(seller, "orders", sale["id"], response="accepted")
    confirmation = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert confirmation["mapping_status"] == "mapped", confirmation["mapping_reason"]
    assert confirmation["mapped_record_id"] == po["id"]
    assert "as ordered" in confirmation["mapping_reason"]

    # 3. The supplier invoices; the shop gets a supplier bill, waiting for a person.
    invoice = create(seller, "invoices", {"number": "INV-77", "customer_name": "Buyer Ltd",
                                          "currency": "EUR", "issue_date": "2026-12-03",
                                          "due_date": "2027-01-02", "source_order_id": sale["id"]})
    for line in sale_lines:
        create(seller, "invoice_lines", {"invoice_id": invoice["id"], "description": line["description"],
                                         "quantity": line["quantity"],
                                         "unit_price_cents": line["unit_price_cents"]})
    put(seller, "invoices", invoice["id"], {"subtotal_cents": 23200, "total_cents": 23200,
                                            "status": "sent"})
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"])
    arrived = only(buyer.records("exchange_inbox"), document_id=inv_doc)
    assert arrived["mapping_status"] == "mapped", arrived["mapping_reason"]
    bill = get(buyer, "supplier_bills", arrived["mapped_record_id"])
    assert (bill["status"], bill["total_cents"], bill["currency"], bill["number"]) == \
        ("received", "23200", "EUR", "INV-77")
    assert bill["purchase_order_id"] == po["id"] and bill["supplier_domain"] == seller.domain
    assert bill["source"] == "exchange" and bill["due_date"] == "2027-01-02"
    assert len([l for l in buyer.records("supplier_bill_lines") if l["bill_id"] == bill["id"]]) == 2
    # Never paid automatically: no payment anywhere, and the bill waits.
    assert buyer.records("payments") == []
    # The supplier's document is not edited, even by its owner.
    put(buyer, "supplier_bills", bill["id"], {"total_cents": 1}, expect=409)

    # 4. A person approves and pays; the shop tells the supplier.
    put(buyer, "supplier_bills", bill["id"], {"status": "approved"})
    rem_doc = paid_and_remitted(buyer, seller, bill, reference="RF18539007547034")
    put(buyer, "supplier_bills", bill["id"], {"status": "paid", "paid_on": "2026-12-20",
                                              "payment_reference": "RF18539007547034"})

    # 5. At the supplier the remittance is pending until the bank shows it.
    remittance = only(seller.records("exchange_inbox"), document_id=rem_doc)
    assert remittance["mapping_status"] == "awaiting_confirmation", remittance["mapping_reason"]
    assert "RF18539007547034" in remittance["mapping_reason"]
    assert seller.records("payments") == [], "a remittance is a claim, not money"
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "23200"
    status, body = seller.call("clerk", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": remittance["id"]})
    assert status == 403, "recording a payment is staff's"
    status, body = seller.call("owner", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": remittance["id"], "received_on": "2026-12-21"})
    assert status == 200, body
    [payment] = seller.records("payments")
    assert (payment["invoice_id"], payment["amount_cents"], payment["status"],
            payment["received_on"]) == (invoice["id"], "23200", "received", "2026-12-21")
    assert get(seller, "invoices", invoice["id"])["balance_due_cents"] == "0"
    status, body = seller.call("owner", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": remittance["id"]})
    assert status == 409 and len(seller.records("payments")) == 1

    # 6. A credit note points at the bill it credits.
    credit = create(seller, "invoices", {"doc_type": "credit_note", "number": "CN-5",
                                         "customer_name": "Buyer Ltd", "currency": "EUR",
                                         "issue_date": "2026-12-22"})
    create(seller, "invoice_lines", {"invoice_id": credit["id"], "description": "Damaged gasket",
                                     "quantity": 1, "unit_price_cents": 400})
    put(seller, "invoices", credit["id"], {"subtotal_cents": 400, "total_cents": 400})
    cn_doc = sent_and_delivered(seller, "invoices", credit["id"],
                                credits_invoice_id=invoice["id"])
    arrived = only(buyer.records("exchange_inbox"), document_id=cn_doc)
    assert arrived["mapping_status"] == "mapped", arrived["mapping_reason"]
    credit_bill = get(buyer, "supplier_bills", arrived["mapped_record_id"])
    assert (credit_bill["doc_type"], credit_bill["credited_bill_id"], credit_bill["total_cents"]) == \
        ("credit_note", bill["id"], "400")

    # 7. The shop's goods receipt lands against the supplier's order.
    receipt = create(buyer, "receipts", {"order_id": po["id"], "received_on": "2026-12-10"})
    for line in po_lines:
        create(buyer, "receipt_lines", {"receipt_id": receipt["id"], "order_line_id": line["id"],
                                        "description": line["description"],
                                        "quantity_expected": line["quantity"],
                                        "quantity_received": line["quantity"]})
    put(buyer, "receipts", receipt["id"], {"status": "received"})
    rcpt_doc = sent_and_delivered(buyer, "receipts", receipt["id"])
    landed = only(seller.records("exchange_inbox"), document_id=rcpt_doc)
    assert landed["mapping_status"] == "mapped", landed["mapping_reason"]
    assert landed["mapped_record_id"] == sale["id"] and "Widget: 12 received" in landed["mapping_reason"]

    # Every document both sides hold has the same id and a verified receipt.
    for box in (buyer, seller):
        assert all(r["status"] == "delivered" and r["receipt_verified"] == "true"
                   for r in box.records("exchange_outbox"))


def test_a_mapped_purchase_order_is_a_back_office_draft_that_holds_no_stock(trade):
    """Online checkout's orders reserve stock (orders.reserves_stock,
    object_reservations); a partner's purchase order is a draft a person
    has not confirmed, so it must hold nothing on the shelf."""
    import object_reservations
    network, buyer, seller = trade
    _, _, po_doc = purchase_order(buyer, seller)
    sale = get(seller, "orders", only(seller.records("exchange_inbox"),
                                      document_id=po_doc)["mapped_record_id"])
    assert sale["reserves_stock"] == "false"
    assert not object_reservations.reserves(sale)


def test_the_customer_who_owns_an_invoice_cannot_confirm_a_remittance_for_it(trade):
    """Checkout and the biller raise invoices OWNED BY the customer, who may
    still update them (field-limited). Confirming a remittance records a
    payment, which is staff's: the customer is refused and nothing is
    written, as app-payments refuses them a payment directly."""
    network, buyer, seller = trade
    _, _, po_doc = purchase_order(buyer, seller)
    sale_id = only(seller.records("exchange_inbox"), document_id=po_doc)["mapped_record_id"]
    invoice = create(seller, "invoices", {"number": "INV-C", "customer_name": "Buyer Ltd",
                                          "currency": "EUR", "issue_date": "2026-12-03",
                                          "source_order_id": sale_id, "owner_id": "clerk"},
                     user="admin")
    create(seller, "invoice_lines", {"invoice_id": invoice["id"], "description": "Widget",
                                     "quantity": 1, "unit_price_cents": 500, "owner_id": "clerk"},
           user="admin")
    put(seller, "invoices", invoice["id"], {"subtotal_cents": 500, "total_cents": 500})
    status, body = seller.send("invoices", invoice["id"], user="clerk")
    assert status == 403, "a customer does not send documents in the business's name"
    inv_doc = sent_and_delivered(seller, "invoices", invoice["id"])
    bill_id = only(buyer.records("exchange_inbox"), document_id=inv_doc)["mapped_record_id"]
    put(buyer, "supplier_bills", bill_id, {"status": "approved"})
    rem_doc = paid_and_remitted(buyer, seller, get(buyer, "supplier_bills", bill_id))
    remittance = only(seller.records("exchange_inbox"), document_id=rem_doc)
    status, body = seller.call("clerk", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": remittance["id"]})
    assert status == 403, body
    # The object asks the policy too, so a grant of the action to the wrong
    # people (or a call from inside the box) still records nothing.
    import object_exchange_box as xbox
    with seller.active():
        with pytest.raises(xbox.Refusal) as refused:
            xbox.confirm_remittance(str(seller.data_dir), remittance["id"],
                                    {"user_id": "clerk", "roles": []})
    assert refused.value.status == 403
    assert seller.records("payments") == []
    assert only(seller.records("exchange_inbox"),
                document_id=rem_doc)["mapping_status"] == "awaiting_confirmation"
    status, body = seller.call("owner", "POST", "/objects/action_exchange_confirm_remittance",
                               {"inbox_id": remittance["id"]})
    assert status == 200 and len(seller.records("payments")) == 1, body


def test_a_confirmation_that_differs_from_the_order_is_shown_not_applied(trade):
    network, buyer, seller = trade
    po, _, po_doc = purchase_order(buyer, seller)
    sale_id = only(seller.records("exchange_inbox"), document_id=po_doc)["mapped_record_id"]
    widget = [l for l in seller.records("order_lines")
              if l["order_id"] == sale_id and l["description"] == "Widget"][0]
    put(seller, "order_lines", widget["id"], {"quantity": 10})
    # The totals handler is a reaction (off here); stamp what it would.
    put(seller, "orders", sale_id, {"subtotal_cents": 19500, "total_cents": 19500})
    conf_doc = sent_and_delivered(seller, "orders", sale_id, response="amended")
    row = only(buyer.records("exchange_inbox"), document_id=conf_doc)
    assert row["mapping_status"] == "needs_attention"
    assert "amended" in row["mapping_reason"] and "19500" in row["mapping_reason"]
    assert get(buyer, "orders", po["id"])["total_cents"] == "23200", "our order is not rewritten"


def test_an_order_whose_stored_total_disagrees_with_its_lines_is_not_sent(trade):
    """The totals handlers are reactions, off on a stock box: a line edited
    after the total leaves the total stale. Sending either number would put
    one in the partner's books that ours cannot reproduce, so the send is
    refused naming both, and nothing is queued."""
    network, buyer, seller = trade
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-ODD",
                                     "customer_name": "S", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    create(buyer, "order_lines", {"order_id": order["id"], "description": "Widget",
                                  "quantity": 1, "unit_price_cents": 100, "tax_rate_bps": 2000})
    put(buyer, "orders", order["id"], {"subtotal_cents": 100, "tax_cents": 0, "total_cents": 100})
    status, body = buyer.send("orders", order["id"], partner=seller.domain)
    assert status == 409 and body["code"] == "totals_disagree", body
    assert "is 100" in body["error"] and "come to 120" in body["error"]
    assert buyer.records("exchange_outbox") == []
    put(buyer, "orders", order["id"], {"tax_cents": 20, "total_cents": 120})
    doc = sent_and_delivered(buyer, "orders", order["id"], partner=seller.domain)
    row = only(seller.records("exchange_inbox"), document_id=doc)
    assert row["mapping_status"] == "mapped", row["mapping_reason"]


def test_an_order_with_no_totals_stamped_is_totalled_on_send(trade):
    """A box with the totals handlers off never stamps a total. Phase 0
    would have sent such an order for 0; the sender now stamps what the
    handler would have, so its own order and the partner's agree."""
    network, buyer, seller = trade
    order = create(buyer, "orders", {"doc_type": "purchase", "number": "PO-RAW",
                                     "customer_name": "S", "currency": "EUR",
                                     "order_date": "2026-12-01"})
    create(buyer, "order_lines", {"order_id": order["id"], "description": "Widget",
                                  "quantity": "2.5", "unit_price_cents": 400, "tax_rate_bps": 2000})
    doc = sent_and_delivered(buyer, "orders", order["id"], partner=seller.domain)
    assert get(buyer, "orders", order["id"])["total_cents"] == "1200"
    row = only(seller.records("exchange_inbox"), document_id=doc)
    assert row["mapping_status"] == "mapped", row["mapping_reason"]
    assert get(seller, "orders", row["mapped_record_id"])["total_cents"] == "1200"


def test_a_received_order_whose_lines_do_not_add_up_is_flagged(trade):
    """Our sender refuses to send such a thing; another engine might not.
    The receiver checks on its own and still makes the draft, flagged."""
    from test_exchange_protocol import envelope_from, post, wire_from
    network, buyer, seller = trade
    envelope = envelope_from(buyer, seller.domain, body={
        "number": "PO-ODD", "issue_date": "2026-12-01", "currency": "EUR",
        "lines": [{"line_id": "1", "description": "Widget", "quantity": "1",
                   "unit_price_minor": 100, "line_extension_minor": 100, "tax_rate_bps": 2000}],
        "totals": {"line_extension_minor": 100, "tax_minor": 0, "payable_minor": 100}})
    status, answer = post(network, seller, wire_from(buyer, envelope))
    assert status == 200, answer
    row = only(seller.records("exchange_inbox"), document_id=envelope["id"])
    assert row["mapping_status"] == "needs_attention" and "come to 120" in row["mapping_reason"]
    assert row["mapped_record_id"], "the draft order is still made, for a person to look at"


def test_a_document_nothing_can_map_waits_and_maps_once_the_package_arrives():
    with two_companies(["app-orders"], PACKAGES) as (network, buyer, seller):
        connect(buyer, seller)
        invoice = create(seller, "invoices", {"number": "INV-1", "customer_name": "Buyer Ltd",
                                              "currency": "EUR", "issue_date": "2026-12-03"})
        create(seller, "invoice_lines", {"invoice_id": invoice["id"], "description": "Widget",
                                         "quantity": 1, "unit_price_cents": 500})
        put(seller, "invoices", invoice["id"], {"subtotal_cents": 500, "total_cents": 500})
        doc = sent_and_delivered(seller, "invoices", invoice["id"], partner=buyer.domain)
        row = only(buyer.records("exchange_inbox"), document_id=doc)
        assert row["mapping_status"] == "needs_attention"
        assert "supplier_bills" in row["mapping_reason"], row["mapping_reason"]
        status, counts = buyer.call("owner", "GET", "/collections/exchange_inbox/records"
                                                    "?mapping_status=needs_attention")
        assert status == 200 and len(counts["records"]) == 1
        with buyer.active():
            object_packages.install_package("app-bills", root=buyer.sandbox.packages_dir,
                                            base_dir=buyer.data_dir,
                                            object_roots=[buyer.sandbox.objects_dir])
        status, body = buyer.admin("remap", inbox_id=row["id"])
        assert status == 200 and body["mapping_status"] == "mapped", body
        status, body = buyer.admin("remap", inbox_id=row["id"])
        assert status == 409, "a mapped document is never mapped twice"
        assert len(buyer.records("supplier_bills")) == 1


def test_the_partner_principal_can_create_what_documents_become_and_nothing_else(trade):
    """What a partner can cause on our box is declared in app-exchange's
    rules: create orders and their lines, supplier bills and their lines,
    and the application of a credit note it sent (supplier_bill_credits).
    Not read anything, not touch invoices or payments, not update."""
    network, buyer, seller = trade
    with seller.active():
        access = object_access.Access({"user_id": "exchange-partner:shop.example",
                                       "roles": ["exchange_partner"]}, base_dir=seller.data_dir)
        row = {"id": "x", "owner_id": "owner"}
        for collection in ("orders", "order_lines", "supplier_bills", "supplier_bill_lines",
                           "supplier_bill_credits"):
            assert access.can("create", collection, row), collection
            assert not access.can("read", collection, row), collection
            assert not access.can("update", collection, row), collection
            assert not access.can("delete", collection, row), collection
        for collection in ("invoices", "payments", "trading_partners", "exchange_inbox",
                           "fin_journals", "contacts", "supplier_payments",
                           "supplier_payment_lines", "invoice_credits"):
            assert not access.can("create", collection, row), collection


def test_rules_declare_exactly_the_partner_principal_grants():
    rules = json.loads(open("packages/app-exchange/permissions/rules.json").read())["rules"]
    partner = sorted((r["collection"], tuple(r["actions"])) for r in rules
                     if r["principal"] == "role:exchange_partner")
    assert partner == [("order_lines", ("create",)), ("orders", ("create",)),
                       ("supplier_bill_credits", ("create",)),
                       ("supplier_bill_lines", ("create",)), ("supplier_bills", ("create",))]
