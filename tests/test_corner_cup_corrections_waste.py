"""The counter café (corrections after payment and the waste log); see tests/corner_cup_helpers.py.

Split from the former tests/test_corner_cup.py: the Haiku "Corner Cup" simulation,
through the HTTP API in process, permission enforcement on."""

from __future__ import annotations

import pytest

from corner_cup_helpers import (  # noqa: F401
    books_cafe,
    cafe,
    _cafe_box,
    _correct,
    _get,
    _line_of,
    _lines,
    _on_hand,
    _paid_sale,
    _pay,
    _rows,
    _sell,
    _setting,
    _void,
    _waste,
)


# --- 4. after payment, a correction is a new record citing the item ------------------


def test_a_cashier_takes_payment_at_the_counter(cafe):
    """Corner Cup's cashiers had no way to record the money they took
    except the owner's login. The action takes the open balance and the
    ledger still refuses a second payment over it."""
    sale = _sell(cafe, ("soup", "1"))
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"order_id": sale["order_id"], "method": "cash"})
    assert status == 200 and body["amount_cents"] == 650, body
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"
    status, body = cafe.call("cara", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "100"})
    assert status == 409, body
    status, body = cafe.call("cust", "POST", "/objects/action_counter_pay",
                             {"invoice_id": sale["invoice_id"]})
    assert status == 403, body


def test_a_paid_item_is_refunded_by_a_line_refund_that_cites_it(cafe):
    """The soup-for-salad case done right: the charge stays as it was, the
    refund names the item, how many, why and who approved it."""
    _setting(cafe, "counter.refund_approval_threshold_cents", "1000")
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    soup = _line_of(cafe, sale, "soup")
    status, body = _correct(cafe, soup["id"], user="mo", note="made salad by mistake")
    assert status == 200, body
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["order_line_id"] == soup["id"] and refund["quantity"] == "1"
    assert refund["amount_cents"] == "650" and refund["reason_code"] == "wrong_item_by_staff"
    assert refund["invoice_line_id"]
    assert _get(cafe, "invoice_lines", refund["invoice_line_id"])["order_line_id"] == soup["id"]
    # The sale itself is untouched: what was charged stays true.
    assert _get(cafe, "order_lines", soup["id"])["unit_price_cents"] == "650"
    assert _get(cafe, "invoices", sale["invoice_id"])["total_cents"] == "950"
    # The same soup cannot be given back twice, by refund or credit note.
    status, body = _correct(cafe, soup["id"], user="mo")
    assert status == 409 and "already corrected" in body["error"], body
    status, body = _correct(cafe, soup["id"], user="mo", settle="credit_note")
    assert status == 409, body


@pytest.fixture()
def follows(monkeypatch):
    """Reactions on, the way a box running the daemon has them: replay the
    change log so system_invoice_status sees the storage-level writes the
    counter actions make. Returns a function that replays until quiet."""
    import object_change_dispatch

    def replay(box):
        for _ in range(8):
            outcome = object_change_dispatch.dispatch_pending(
                base_dir=box.data_dir, roots=[box.objects_dir])
            assert outcome["errors"] == 0, outcome["results"]
            if not outcome["processed"]:
                return
        raise AssertionError("change dispatch never went quiet")

    monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    return replay


def _money(box, invoice_id):
    invoice = _get(box, "invoices", invoice_id)
    return (invoice["status"], invoice["total_cents"], invoice["credited_cents"],
            invoice["amount_paid_cents"], invoice["balance_due_cents"])


def test_refunding_a_paid_item_is_a_credit_note_and_a_refund_so_nothing_is_dunned(cafe, follows):
    """Decision 1 (2026-11-30): a debt is cancelled only by a credit note,
    so "refund this soup" is a credit note (the soup is no longer owed) and
    a refund (the money goes back). The refund alone used to leave the soup
    owing on a bill the customer had paid, and the aging pass would have
    dunned them for it. Refund the rest and the invoice reads refunded."""
    follows(cafe)
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "0", "950", "0")
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 200, body
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["credit_note_id"] == body["credit_note_id"]
    note = _get(cafe, "invoices", body["credit_note_id"])
    assert (note["doc_type"], note["total_cents"]) == ("credit_note", "650")
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "650", "300", "0")
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], user="mo")
    assert status == 200, body
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("refunded", "950", "950", "0", "0")


def test_a_credit_note_on_a_paid_bill_reads_credit_owed_until_the_money_goes_back(cafe, follows):
    """A counter credit note on a fully paid invoice made balance_due
    negative and the status still said paid. Status follows the money: the
    shop owes the customer 300 (credit_owed) until a refund citing the
    credit note pays it out, and then the bill is simply paid for what was
    kept."""
    follows(cafe)
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "tea")["id"], user="mo",
                            settle="credit_note", reason_code="quality")
    assert status == 200, body
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("credit_owed", "950", "300", "950", "-300")
    payment = next(p for p in _rows(cafe, "payments") if p["invoice_id"] == sale["invoice_id"])
    for amount, expected in (("301", 409), ("300", 201)):
        status, out = cafe.call("mo", "POST", "/collections/refunds/records",
                                {"payment_id": payment["id"], "amount_cents": amount,
                                 "refunded_on": "2026-11-30",
                                 "credit_note_id": body["credit_note_id"]})
        assert status == expected, out
    follows(cafe)
    assert _money(cafe, sale["invoice_id"]) == ("paid", "950", "300", "650", "0")


def test_a_payment_cannot_pay_what_a_credit_note_already_cancelled(cafe):
    """The overpayment ceiling knew refunds and not credit notes, so a bill
    of 950 with the tea voided (credited 300) took a payment of 950 and
    read 300 overpaid."""
    sale = _sell(cafe, ("soup", "1"), ("tea", "1"))
    status, body = _void(cafe, _line_of(cafe, sale, "tea")["id"])
    assert status == 200, body
    status, body = cafe.call("mo", "POST", "/collections/payments/records",
                             {"invoice_id": sale["invoice_id"], "amount_cents": "950",
                              "method": "cash", "received_on": "2026-11-30"})
    assert status == 409 and "650" in body["error"], body
    _pay(cafe, sale["invoice_id"], amount="650")
    assert _get(cafe, "invoices", sale["invoice_id"])["balance_due_cents"] == "0"


def test_a_cashier_with_a_managers_approval_still_gives_no_money_back(cafe):
    """The owner's decision B3b (2026-12-06): refunds and credits are a
    manager's. With enforcement on, a cashier holding a valid approval is
    refused before anything is written, and the approval stays unspent."""
    _setting(cafe, "counter.refund_approval_threshold_cents", "500")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    # A cashier cannot approve themselves.
    status, body = cafe.call("cara", "POST", "/collections/counter_approvals/records",
                             {"kind": "refund", "order_line_id": soup["id"],
                              "max_amount_cents": "650"})
    assert status == 403, body
    status, approval = cafe.call("lee", "POST", "/collections/counter_approvals/records",
                                 {"kind": "refund", "order_line_id": soup["id"],
                                  "max_amount_cents": "650", "reason_code": "quality"})
    assert status == 201, approval
    approval_id = approval["record"]["id"] if "record" in approval else approval["id"]
    status, body = _correct(cafe, soup["id"], approval_id=approval_id, reason_code="quality")
    assert status == 403 and body["manager_required"] is True, body
    assert _rows(cafe, "refunds") == []
    assert not _get(cafe, "counter_approvals", approval_id).get("used_at")


def test_a_cashier_needs_a_managers_approval_above_the_threshold_when_unenforced():
    """Unenforced, the counter behaves as before app-counter 0.10.0: a
    cashier corrects up to the threshold, and above it with an approval."""
    with _cafe_box(enforce=False) as cafe:
        _cashier_needs_an_approval(cafe)


def _cashier_needs_an_approval(cafe):
    _setting(cafe, "counter.refund_approval_threshold_cents", "500")
    sale = _paid_sale(cafe, ("soup", "1"))
    soup = _line_of(cafe, sale, "soup")
    status, body = _correct(cafe, soup["id"])
    assert status == 403 and body["approval_required"] is True, body
    assert _rows(cafe, "refunds") == []
    # Unenforced, only the admin token writes through the records API; the
    # approval is lee's (the shift lead's) as it would be over their sign-in.
    status, approval = cafe.call("admin", "POST", "/collections/counter_approvals/records",
                                 {"kind": "refund", "order_line_id": soup["id"],
                                  "max_amount_cents": "650", "reason_code": "quality",
                                  "owner_id": "lee"})
    assert status == 201, approval
    approval_id = approval["record"]["id"] if "record" in approval else approval["id"]
    status, body = _correct(cafe, soup["id"], approval_id=approval_id, reason_code="quality")
    assert status == 200, body
    assert body["approved_by"] == "lee"
    refund = _get(cafe, "refunds", body["refund_id"])
    assert refund["approved_by"] == "lee" and refund["approval_id"] == approval_id
    assert _get(cafe, "counter_approvals", approval_id)["used_for"] == f"refunds/{refund['id']}"


def test_a_manager_corrects_without_asking_anybody_and_is_named_the_approver(cafe):
    sale = _paid_sale(cafe, ("soup", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 200, body
    assert _get(cafe, "refunds", body["refund_id"])["approved_by"] == "mo"


def test_a_credit_note_names_the_invoice_and_the_item_it_credits(cafe):
    sale = _paid_sale(cafe, ("tea", "2"))
    tea = _line_of(cafe, sale, "tea")
    status, body = _correct(cafe, tea["id"], user="mo", settle="credit_note",
                            reason_code="quality")
    assert status == 200, body
    note = _get(cafe, "invoices", body["credit_note_id"])
    assert note["doc_type"] == "credit_note" and note["credits_invoice_id"] == sale["invoice_id"]
    assert note["total_cents"] == "300" and note["reason_code"] == "quality"
    [credit_line] = _lines(cafe, "invoice_lines", "invoice_id", note["id"])
    assert credit_line["order_line_id"] == tea["id"] and credit_line["line_total_cents"] == "300"
    # One tea left to correct, and no more.
    status, body = _correct(cafe, tea["id"], user="mo", quantity="2")
    assert status == 409, body
    status, body = _correct(cafe, tea["id"], user="mo", quantity="1")
    assert status == 200, body


def test_an_unpaid_item_is_voided_not_corrected(cafe):
    sale = _sell(cafe, ("soup", "1"))
    status, body = _correct(cafe, _line_of(cafe, sale, "soup")["id"], user="mo")
    assert status == 409 and "void" in body["error"], body


def test_a_refund_cannot_cite_an_item_of_another_sale_or_more_than_was_sold(cafe):
    """The ceiling is the ledger's locked check, so it holds for a
    manager's refund over the plain records API too."""
    first = _paid_sale(cafe, ("soup", "1"))
    second = _paid_sale(cafe, ("tea", "1"))
    payment = next(p for p in _rows(cafe, "payments") if p["invoice_id"] == first["invoice_id"])
    tea = _line_of(cafe, second, "tea")
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {"payment_id": payment["id"], "amount_cents": "300",
                              "refunded_on": "2026-11-30", "order_line_id": tea["id"],
                              "quantity": "1"})
    assert status == 409 and "not on the order" in body["error"], body
    soup = _line_of(cafe, first, "soup")
    status, body = cafe.call("mo", "POST", "/collections/refunds/records",
                             {"payment_id": payment["id"], "amount_cents": "300",
                              "refunded_on": "2026-11-30", "order_line_id": soup["id"],
                              "quantity": "2"})
    assert status == 409 and "more than was sold" in body["error"], body


# --- 8. the waste log ----------------------------------------------------------------


def test_waste_by_count_moves_stock_and_says_who_why_and_what_it_cost(cafe):
    _setting(cafe, "shop.stock_location", "shelf")
    status, body = _waste(cafe, mode="count", product_id="soup", quantity="3",
                          destination="compost", note="burnt pot")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["owner_id"] == "cara" and row["reason_code"] == "quality"
    assert row["estimated_cost_cents"] == "600" and row["destination"] == "compost"
    move = _get(cafe, "stock_moves", row["stock_move_id"])
    assert move["reason"] == "waste" and move["quantity"] == "3"
    assert _on_hand(cafe, "soup") == 17


def test_waste_by_weight_estimates_a_cost_per_kilo_and_moves_no_stock(cafe):
    _setting(cafe, "counter.waste_cost_per_kg_cents", "400")
    _setting(cafe, "counter.waste_cost_per_kg_cents.coffee_grounds", "50")
    status, body = _waste(cafe, mode="weight", category="peelings", weight_grams="2250",
                          destination="digester")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["estimated_cost_cents"] == "900" and row["cost_per_kg_cents"] == "400"
    assert not row.get("stock_move_id")
    status, body = _waste(cafe, mode="weight", category="coffee_grounds", weight_grams="3000")
    assert body["estimated_cost_cents"] == 150
    assert [m for m in _rows(cafe, "stock_moves") if m["reason"] == "waste"] == []


def test_weight_with_no_cost_per_kilo_is_recorded_without_pretending_it_cost_nothing(cafe):
    status, body = _waste(cafe, mode="weight", category="peelings", weight_grams="1000")
    assert status == 200, body
    assert body["estimated_cost_cents"] is None and "counter.waste_cost_per_kg_cents" in body["warnings"][0]
    assert not _get(cafe, "waste_logs", body["waste_log_id"]).get("estimated_cost_cents")


def test_a_destination_needing_a_licence_is_recorded_and_warned_about_never_judged(cafe):
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="animal_feed", needs_licence="true")
    assert status == 200, body
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["needs_licence"] == "true" and "none was recorded" in row["licence_warning"]
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="rendering", needs_licence="true",
                          licence_number="ABP-123", licence_expires_on="2020-01-31")
    row = _get(cafe, "waste_logs", body["waste_log_id"])
    assert row["licence_number"] == "ABP-123" and "expired on 2020-01-31" in row["licence_warning"]
    status, body = _waste(cafe, mode="weight", category="scraps", weight_grams="5000",
                          destination="rendering", needs_licence="true",
                          licence_number="ABP-123", licence_expires_on="2099-01-31")
    assert _get(cafe, "waste_logs", body["waste_log_id"])["licence_warning"] == ""


def test_waste_needs_a_waste_reason_a_stock_location_and_staff(cafe):
    status, body = _waste(cafe, mode="count", product_id="soup", reason_code="goodwill")
    assert status == 422, body
    status, body = _waste(cafe, mode="count", product_id="soup")
    assert status == 409 and "shop.stock_location" in body["error"], body
    assert _rows(cafe, "waste_logs") == []
    status, body = _waste(cafe, user="cust", mode="weight", category="x", weight_grams="1")
    assert status == 403, body
    status, body = _waste(cafe, mode="weight", category="x", weight_grams="1", destination="river")
    assert status == 400, body


def test_waste_says_when_the_books_will_not_receive_it(books_cafe):
    box = books_cafe
    box.add_user("cara", roles=["cashier"])
    _setting(box, "shop.stock_location", "shelf")
    status, body = _waste(box, mode="count", product_id="soup", quantity="1")
    assert status == 200, body
    assert "inventory.journal.inventory_account" in body["books_warning"]
    _setting(box, "inventory.journal.inventory_account", "1300")
    _setting(box, "inventory.journal.shrinkage_account", "5200")
    status, body = _waste(box, mode="count", product_id="soup", quantity="1")
    assert "has no account" in body["books_warning"]
