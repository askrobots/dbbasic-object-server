"""Decision 1 (owner, 2026-11-30): an issued invoice's total never changes,
and its status follows the money.

object_corrections.money_status is the one rule system_invoice_status and
the aging pass both read. The table is the decision written down: a debt is
cancelled only by a credit note; a refund on its own gives money back and
cancels nothing, so the invoice reopens; refunding a sale is a credit note
plus a refund and reads refunded; a balance below zero is credit owed to
the customer. tests/test_findings_handlers.py (M3, M4) and
tests/test_corner_cup_*.py drive the same rule through the real handlers.
"""

import json

import pytest

import object_corrections
from test_findings_handlers import env  # noqa: F401 -- the isolated install fixture


@pytest.mark.parametrize("current,total,received,refunded,credited,expected", [
    ("sent", 2000, 0, 0, 0, "sent"),
    ("sent", 2000, 500, 0, 0, "partial"),
    ("partial", 2000, 2000, 0, 0, "paid"),
    # A refund with no credit note: the money went back, the debt stands.
    ("paid", 2000, 2000, 2000, 0, "sent"),
    ("paid", 2000, 2000, 800, 0, "partial"),
    # A bounced or deleted payment leaves nothing received.
    ("paid", 2000, 0, 0, 0, "sent"),
    # overdue is the aging pass's word and stays while anything is owed.
    ("overdue", 2000, 500, 0, 0, "overdue"),
    ("overdue", 2000, 2000, 0, 0, "paid"),
    # Credit notes cancel debt.
    ("sent", 950, 0, 0, 300, "sent"),
    ("sent", 950, 650, 0, 300, "paid"),
    ("sent", 950, 0, 0, 950, "credited"),
    # A credit note on a paid bill: the shop owes the customer.
    ("paid", 950, 950, 0, 300, "credit_owed"),
    ("paid", 950, 950, 300, 300, "paid"),
    # Refunding the whole sale: credit note plus refund.
    ("paid", 950, 950, 0, 950, "credit_owed"),
    ("credit_owed", 950, 950, 950, 950, "refunded"),
    # Overpaid with no credit at all is also credit owed.
    ("partial", 1000, 1200, 0, 0, "credit_owed"),
    # Not the money's to move.
    ("draft", 1000, 1000, 0, 0, "draft"),
    ("void", 1000, 0, 0, 0, "void"),
])
def test_status_follows_the_money(current, total, received, refunded, credited, expected):
    assert object_corrections.money_status(
        current, total=str(total), received=str(received), refunded=str(refunded),
        credited=str(credited)) == expected


def test_a_credited_invoice_reads_credited_and_takes_no_payment_for_the_credit(env):
    """Through the real handler (HTTP, handlers on): an invoice of 2000
    credited 500 owes 1500, so a payment of 2000 is an overpayment (the
    ceiling knew refunds and not credit notes), 1500 settles it, and a
    credit for the rest of a fresh invoice reads credited, not paid."""
    from test_findings_handlers import _invoice, _paid_state
    env.install("app-settings", "app-invoices", "app-payments")
    env.enable_handlers()
    _invoice(env, "inv1")
    env.create("invoices", {"id": "cn1", "doc_type": "credit_note", "number": "CN-1",
                            "customer_name": "Ada", "status": "sent",
                            "credits_invoice_id": "inv1", "subtotal_cents": "500",
                            "total_cents": "500", "owner_id": "u1"})
    status, body = env.http("POST", "/collections/invoice_credits/records", {
        "credit_note_id": "cn1", "invoice_id": "inv1", "amount_cents": "500",
        "owner_id": "u1"})
    assert status == 201, body
    assert _paid_state(env, "inv1") == ("sent", 0, 1500)
    status, body = env.http("POST", "/collections/payments/records", {
        "invoice_id": "inv1", "amount_cents": "2000", "method": "card",
        "received_on": "2026-11-02", "owner_id": "u1"})
    assert status == 409 and "1500" in json.dumps(body), body
    status, body = env.http("POST", "/collections/payments/records", {
        "invoice_id": "inv1", "amount_cents": "1500", "method": "card",
        "received_on": "2026-11-02", "owner_id": "u1"})
    assert status == 201, body
    assert _paid_state(env, "inv1") == ("paid", 1500, 0)

    _invoice(env, "inv2")
    env.create("invoices", {"id": "cn2", "doc_type": "credit_note", "number": "CN-2",
                            "customer_name": "Ada", "status": "sent",
                            "credits_invoice_id": "inv2", "subtotal_cents": "2000",
                            "total_cents": "2000", "owner_id": "u1"})
    status, body = env.http("POST", "/collections/invoice_credits/records", {
        "credit_note_id": "cn2", "invoice_id": "inv2", "amount_cents": "2000",
        "owner_id": "u1"})
    assert status == 201, body
    assert _paid_state(env, "inv2") == ("credited", 0, 0)


def test_every_status_the_rule_can_answer_is_a_move_the_invoices_ladder_allows():
    """The rule and the schema must agree, or a move is refused by the
    ladder and the refusal swallowed -- which is exactly how a fully
    refunded invoice stayed paid (finding M3)."""
    import json
    from pathlib import Path
    schema = json.loads((Path(__file__).resolve().parents[1] / "packages" / "app-invoices"
                         / "schemas" / "invoices.json").read_text())
    [status] = [f for f in schema["fields"] if f["name"] == "status"]
    for state in object_corrections.MONEY_STATES:
        assert state in status["enum"]
        for other in object_corrections.MONEY_STATES - {state}:
            assert other in status["transitions"][state], (state, other)
