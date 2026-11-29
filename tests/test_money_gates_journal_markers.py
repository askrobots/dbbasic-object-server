"""fin_journals.generated_from is the machine's: a person cannot plant,
change or clear the marker a composer uses to know it has booked a fact.

object_finance.compose_posted_journal -- every booking handler, the
reversal action, the cash count -- scans fin_journals for its marker
across every owner and, finding it, answers "already composed". The
field is not read_only (the composers and object_materialize write it
through ordinary storage-level calls), and the permission rule lets any
signed-in user create journals of their own. So a user who typed
`payments/<id>` into a draft of their own made that payment's journal
unbookable for whoever owned it, and blanking the marker on a
machine-made draft let the next pass compose the same fact again.
hook_fin_journals now refuses both for anybody who is not an admin.
"""

from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    books_site, fresh_handler_index, must, ok,
)

import object_finance

LINES = [{"account_id": "cash", "debit_cents": 10000},
         {"account_id": "revenue", "credit_cents": 10000}]


def refused(result, what):
    status, body = result
    assert status == 409 and "generated_from" in body.get("error", ""), (what, status, body)


def compose(site, marker, *, owner="ann", post=True):
    return object_finance.compose_posted_journal(
        site.data, generated_from=marker, date="2026-03-10", description="payment p1",
        lines=LINES, owner_id=owner, actor="payments_books", post=post)


def test_a_planted_marker_does_not_stop_the_payment_being_booked(tmp_path, monkeypatch):
    """Seen before the fix: POST answered 201, and the payment's composer
    then answered "already composed: payments/p1" and booked nothing."""
    site = books_site(tmp_path, monkeypatch)

    refused(site.post("fin_journals", "ann", {"id": "plant", "date": "2026-03-10",
                                              "description": "nothing",
                                              "generated_from": "payments/p1"}),
            "plant a payment's marker on a new draft")
    assert not site.exists("fin_journals", "plant")

    result = compose(site, "payments/p1")
    assert result.get("ok") and "skipped" not in result, result
    (booked,) = site.rows("fin_journals", generated_from="payments/p1")
    assert booked["status"] == "posted" and booked["owner_id"] == "ann"


def test_a_marker_cannot_be_added_to_a_journal_after_it_is_created(tmp_path, monkeypatch):
    site = books_site(tmp_path, monkeypatch)
    ok(site.post("fin_journals", "ann", {"id": "j1", "date": "2026-03-10",
                                         "description": "typed by hand"}), "a hand-typed draft")

    refused(site.put("fin_journals", "j1", "ann", {"generated_from": "payments/p1"}),
            "add a marker")
    assert site.get("fin_journals", "j1")["generated_from"] == ""
    assert "skipped" not in compose(site, "payments/p1")


def test_a_machine_drafts_marker_is_neither_changed_nor_cleared_but_the_draft_is_still_edited(
        tmp_path, monkeypatch):
    """A recurring template without auto_post leaves a draft for a person to
    finish. They edit it as before -- a client that sends the whole row back
    with the marker unchanged edits nothing about it -- and post it; they
    cannot blank the marker (the next pass would compose it again) or
    re-point it at another fact."""
    site = books_site(tmp_path, monkeypatch)
    drafted = compose(site, "fin_recurring/r1:2026-03-01", post=False)
    journal_id = drafted["journal_id"]
    must(site.get("fin_journals", journal_id)["status"] == "draft", f"not a draft: {drafted}")

    for marker in ("", "payments/p1"):
        refused(site.put("fin_journals", journal_id, "ann", {"generated_from": marker}),
                f"set the marker to {marker!r}")

    row = site.get("fin_journals", journal_id)
    ok(site.put("fin_journals", journal_id, "ann", {**{k: row[k] for k in (
        "date", "description", "generated_from", "reference")}, "description": "March rent"}),
       "edit the draft, sending the marker back as it is")
    ok(site.put("fin_journals", journal_id, "ann", {"status": "posted"}), "post it")

    stored = site.get("fin_journals", journal_id)
    assert (stored["description"], stored["status"], stored["generated_from"]) == (
        "March rent", "posted", "fin_recurring/r1:2026-03-01")
    assert compose(site, "fin_recurring/r1:2026-03-01")["journal_id"] == journal_id


def test_a_hand_typed_journal_with_a_blank_marker_is_unaffected(tmp_path, monkeypatch):
    site = books_site(tmp_path, monkeypatch)
    ok(site.post("fin_journals", "ann", {"id": "j1", "date": "2026-03-10", "description": "sale",
                                         "generated_from": ""}), "blank marker sent explicitly")
    ok(site.put("fin_journals", "j1", "ann", {"description": "sale, corrected",
                                              "generated_from": "  "}), "whitespace is blank")
    ok(site.delete("fin_journals", "j1", "ann"), "and a draft is still deleted")


def test_an_admin_can_still_repair_a_marker(tmp_path, monkeypatch):
    """The admin token is the repair path (a journal booked by hand for a
    payment whose handler was off, given the marker so the handler never
    books it twice)."""
    site = books_site(tmp_path, monkeypatch)
    ok(site.post("fin_journals", "admin", {"id": "j1", "date": "2026-03-10",
                                           "description": "booked by hand", "owner_id": "ann",
                                           "generated_from": "payments/p1"}), "admin sets a marker")
    assert compose(site, "payments/p1") == {
        "ok": True, "skipped": "already composed: payments/p1", "journal_id": "j1",
        "posted": False}
