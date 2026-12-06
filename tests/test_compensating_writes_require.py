"""A write that undoes this request's own earlier write is not refused.

Third closing check of the require work (2026-12-06, LOW): two compensating
writes carried the caller's row check. When it refused (a require that the
row as finally stored falls outside, or a rule saved between the up-front
check and the write), the undo did not happen:

- checkout's gift-card reversal: the card stayed charged with no payment
  recorded, and the "needs a human" answer was skipped (the refusal
  escaped instead);
- counter_correct's void of the credit-note header it had just written: the
  empty credit note stood.

Both undo exactly what this request wrote, which was judged when it was
written; the guard holds them to that (rule 6b of
tests/test_object_access_guard.py). Here the row check is made to refuse
the undo's collection, as a rule changed under the request would, and the
forward step after the first write is made to fail.
"""

from __future__ import annotations

import object_access
import object_records

import test_findings_actions as tfa
from corner_cup_helpers import _get, _line_of, _paid_sale, _rows, cafe  # noqa: F401


def _refuse_row_check(monkeypatch, action, collection):
    real = object_access.Access.row_check

    def row_check(self, wanted_action, wanted_collection):
        if (wanted_action, wanted_collection) == (action, collection):
            return lambda row: "refused in this test, as a require changed under the request would"
        return real(self, wanted_action, wanted_collection)
    monkeypatch.setattr(object_access.Access, "row_check", row_check)


def _fail_create(monkeypatch, collection):
    real = object_records.create_collection_record

    def create(name, record, *args, **kwargs):
        if name == collection:
            raise RuntimeError(f"{collection} could not be written (test)")
        return real(name, record, *args, **kwargs)
    monkeypatch.setattr(object_records, "create_collection_record", create)


# --- checkout: the gift-card reversal -------------------------------------------------

def test_a_gift_card_charge_whose_payment_fails_is_reversed_even_if_a_check_would_refuse(
        tmp_path, monkeypatch):
    data_dir, root = tfa.gift_card_shop(tmp_path, monkeypatch)
    assert tfa.balance(data_dir) == 1000
    _refuse_row_check(monkeypatch, "create", "wallet_entries")
    _fail_create(monkeypatch, "payments")
    answer = tfa.checkout(root, "tok-a", gift_card_code="GC-TEST")
    assert "charge has been reversed" in str(answer), answer
    assert tfa.balance(data_dir) == 1000, "the card is not left charged"
    reversals = [row for row in tfa.rows(data_dir, "wallet_entries")
                 if row.get("generated_from", "").startswith("checkout_reversal/")]
    assert len(reversals) == 1 and reversals[0]["amount_minor"] == "1000"


def test_a_reversal_that_cannot_be_written_for_any_reason_asks_for_a_human(
        tmp_path, monkeypatch):
    data_dir, root = tfa.gift_card_shop(tmp_path, monkeypatch)
    real = object_records.create_collection_record

    def create(name, record, *args, **kwargs):
        if name == "payments":
            raise RuntimeError("payments could not be written (test)")
        if name == "wallet_entries" and str(record.get("generated_from", "")).startswith(
                "checkout_reversal/"):
            raise OSError("disk full (test)")
        return real(name, record, *args, **kwargs)
    monkeypatch.setattr(object_records, "create_collection_record", create)
    answer = tfa.checkout(root, "tok-a", gift_card_code="GC-TEST")
    assert "needs a human" in str(answer), answer


# --- counter_correct: voiding the credit note it just wrote ---------------------------

def _credit_notes(box):
    return [row for row in _rows(box, "invoices") if row.get("doc_type") == "credit_note"]


def test_a_credit_note_whose_credit_fails_is_voided_even_if_a_check_would_refuse(
        cafe, monkeypatch):  # noqa: F811
    sale = _paid_sale(cafe, ("soup", "1"), ("tea", "1"))
    soup = _line_of(cafe, sale, "soup")
    _refuse_row_check(monkeypatch, "update", "invoices")
    _fail_create(monkeypatch, "invoice_credits")
    status, body = cafe.call("mo", "POST", "/objects/action_counter_correct",
                             {"order_line_id": soup["id"], "quantity": "1",
                              "reason_code": "wrong_item_by_staff"})
    assert status == 409 and "Nothing was recorded" in body["error"], (status, body)
    notes = _credit_notes(cafe)
    assert len(notes) == 1 and notes[0]["status"] == "void", notes
    assert _rows(cafe, "refunds") == []
