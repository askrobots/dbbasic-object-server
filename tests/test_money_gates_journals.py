"""Posted journals, closed periods and their lines: what is final, and that
ordinary bookkeeping and the machine composers still work.

tests/test_findings_money_gates.py holds the reproductions. This file is
the rest of the same change:

  * `fin_journals` declares `locked_when` on `status: posted` -- nobody,
    the admin token included, edits or deletes a posted journal;
  * hook_fin_journals refuses the delete of a journal dated in a closed
    period (it already refused the edit), posted or not;
  * hook_fin_journal_lines refuses a create, update or delete that touches
    a posted journal or one in a closed period, checking the journal a
    line LEAVES as well as the one it joins;
  * a draft in an open period is still freely composed, and
    object_finance.compose_posted_journal (every booking handler) still
    drafts, writes lines and posts.
"""

import json

import pytest

import object_finance
import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    PACKAGES, books_site, closed_year, failing_reads, fresh_handler_index, journal, must, ok,
    totals,
)


def refused(result, *, code, status=409):
    got, body = result
    assert got == status and body.get("code") == code, (got, body)
    return body


def test_the_schema_declares_posted_final_and_terminal():
    """`status` is deliberately NOT in `except`: with it there, the
    transitions map would decide whether posted can be left, and a later
    edit to that map would quietly reopen every posted journal. The one
    exception is period_review, the review flag a composer sets on a
    journal it had to book after its period closed: marking it reviewed
    changes nothing about the money, and it must be possible on the
    posted journal it is about."""
    schema = json.loads((PACKAGES / "app-finance" / "schemas" / "fin_journals.json").read_text())
    assert schema["locked_when"] == [{
        "when": {"status": ["posted"]}, "except": ["period_review"],
        "message": schema["locked_when"][0]["message"]}]
    assert "reversing journal" in schema["locked_when"][0]["message"]


# --- the journal ----------------------------------------------------------------


def test_a_draft_journal_in_an_open_period_is_still_freely_edited_and_deleted(tmp_path, monkeypatch):
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10", post=False)

    ok(site.put("fin_journals", "j1", "ann", {"date": "2026-03-11", "description": "resale"}),
       "edit the draft")
    ok(site.put("fin_journal_lines", "j1-dr", "ann", {"debit_cents": "12000"}), "edit a line")
    ok(site.put("fin_journal_lines", "j1-cr", "ann", {"credit_cents": "12000"}), "edit the other")
    ok(site.post("fin_journal_lines", "ann", {"id": "j1-x", "journal_id": "j1",
                                              "account_id": "cash", "debit_cents": "5"}), "add")
    ok(site.delete("fin_journal_lines", "j1-x", "ann"), "delete a line")
    ok(site.put("fin_journals", "j1", "ann", {"status": "posted"}), "post")
    assert totals(site, "j1") == (12000, 12000)

    journal(site, "j2", "2026-03-12", post=False)
    ok(site.delete("fin_journal_lines", "j2-dr", "ann"), "delete a draft's line")
    ok(site.delete("fin_journal_lines", "j2-cr", "ann"), "and the other")
    ok(site.delete("fin_journals", "j2", "ann"), "delete the draft")
    assert not site.exists("fin_journals", "j2")


def test_nobody_edits_or_deletes_a_posted_journal_not_even_the_admin_token(tmp_path, monkeypatch):
    """locked_when is about the record, not the caller: there is no bypass,
    which is the difference between it and the hooks around it."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")
    before = site.get("fin_journals", "j1")

    for who in ("ann", "admin"):
        body = refused(site.put("fin_journals", "j1", who, {"reference": "tidy"}),
                       code="record_locked")
        assert body["fields"] == ["reference"] and "reversing journal" in body["error"]
        refused(site.delete("fin_journals", "j1", who), code="record_locked")
    # Un-posting is refused twice over: by the transitions map, which
    # answers first (400), and -- were that map ever loosened -- by the
    # lock, because `status` is not one of its `except` fields (pinned by
    # the schema test above).
    status, body = site.put("fin_journals", "j1", "admin", {"status": "draft"})
    assert status in (400, 409), (status, body)

    assert site.get("fin_journals", "j1") == before


def test_a_storage_level_writer_cannot_touch_a_posted_journal_either(tmp_path, monkeypatch):
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    with pytest.raises(object_records.RecordLockedError):
        object_records.update_collection_record("fin_journals", "j1", {"date": "2026-01-05"},
                                                base_dir=site.data, actor="some_handler")
    with pytest.raises(object_records.RecordLockedError):
        object_records.delete_collection_record("fin_journals", "j1", base_dir=site.data,
                                                actor="some_handler")
    assert site.get("fin_journals", "j1")["date"] == "2026-03-10"


def test_a_posted_journals_rollups_still_follow_its_lines(tmp_path, monkeypatch):
    """Computed fields are never frozen: the totals on a posted journal are
    recomputed by the server when a trusted writer adds a line, which is
    not somebody editing settled data. (The hook is what stops a person
    adding that line.)"""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")
    assert site.get("fin_journals", "j1")["debit_total_cents"] == "10000"

    for line_id, side in (("extra-dr", "debit_cents"), ("extra-cr", "credit_cents")):
        object_records.create_collection_record(
            "fin_journal_lines", {"id": line_id, "journal_id": "j1", side: "500",
                                  "account_id": "cash", "owner_id": "ann"},
            base_dir=site.data, actor="some_composer")

    stored = site.get("fin_journals", "j1")
    assert (stored["debit_total_cents"], stored["credit_total_cents"]) == ("10500", "10500")


def test_a_draft_journal_in_a_closed_period_cannot_be_deleted(tmp_path, monkeypatch):
    """The posted journal in the closed year is covered twice (the lock and
    the hook). A DRAFT dated in a closed year is covered only by the hook,
    and removing it changes what the filed year's journal list says just
    the same."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "d2025", "2025-06-10", post=False)
    ok(site.post("fin_closed_periods", "ann", {"id": "fy2025", "start_date": "2025-01-01",
                                               "end_date": "2025-12-31",
                                               "reason": "FY2025 filed"}), "close FY2025")

    body = refused(site.delete("fin_journals", "d2025", "ann"), code="hook_rejected")
    assert "are closed (FY2025 filed)" in body["error"]
    refused(site.delete("fin_journal_lines", "d2025-dr", "ann"), code="hook_rejected")
    refused(site.delete("fin_journals", "d2025", "admin"), code="hook_rejected")
    assert site.exists("fin_journals", "d2025") and totals(site, "d2025") == (10000, 10000)


def test_reopening_the_period_is_still_the_deliberate_way_back_in(tmp_path, monkeypatch):
    """Deleting the fin_closed_periods row is the documented reopening act.
    It reopens DRAFTS in the period; a posted journal stays final."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "d2025", "2025-06-10", post=False)
    closed_year(site)

    ok(site.delete("fin_closed_periods", "fy2025", "ann"), "reopen FY2025")

    ok(site.put("fin_journal_lines", "d2025-dr", "ann", {"memo": "now editable"}), "draft line")
    refused(site.put("fin_journal_lines", "j2025-dr", "ann", {"debit_cents": "1"}),
            code="hook_rejected")
    refused(site.delete("fin_journals", "j2025", "ann"), code="record_locked")


# --- the lines --------------------------------------------------------------------


def test_a_line_cannot_be_moved_into_a_posted_journal(tmp_path, monkeypatch):
    """The mirror of the reproduction: moving a line OUT of a settled
    journal is refused because of the journal it leaves, moving one IN
    because of the journal it joins."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "posted", "2026-03-10")
    journal(site, "draft", "2026-03-11", post=False)

    body = refused(site.put("fin_journal_lines", "draft-dr", "ann", {"journal_id": "posted"}),
                   code="hook_rejected")

    assert "Journal posted is posted" in body["error"]
    assert totals(site, "posted") == (10000, 10000) and totals(site, "draft") == (10000, 10000)


def test_a_line_moves_freely_between_two_open_drafts(tmp_path, monkeypatch):
    site = books_site(tmp_path, monkeypatch)
    journal(site, "a", "2026-03-10", post=False)
    journal(site, "b", "2026-03-11", post=False)

    ok(site.put("fin_journal_lines", "a-dr", "ann", {"journal_id": "b"}), "move between drafts")

    assert totals(site, "a") == (0, 10000) and totals(site, "b") == (20000, 10000)


def test_an_orphan_line_can_be_cleaned_up(tmp_path, monkeypatch):
    """A line whose journal no longer exists settles nothing. Before posted
    journals were locked, deleting one left exactly these behind."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10", post=False)
    ok(site.delete("fin_journals", "j1", "ann"), "delete the draft, leaving its lines")
    must(len(site.rows("fin_journal_lines", journal_id="j1")) == 2, "expected orphans")

    ok(site.delete("fin_journal_lines", "j1-dr", "ann"), "delete an orphan")
    assert [row["id"] for row in site.rows("fin_journal_lines")] == ["j1-cr"]


def test_the_admin_token_cannot_edit_a_posted_journals_lines(tmp_path, monkeypatch):
    """Unlike payments, there is no admin repair path here: the correction
    for posted books is a reversing journal for everybody."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    refused(site.put("fin_journal_lines", "j1-dr", "admin", {"debit_cents": "1"}),
            code="hook_rejected")
    refused(site.delete("fin_journal_lines", "j1-cr", "admin"), code="hook_rejected")
    refused(site.post("fin_journal_lines", "admin", {
        "id": "x", "journal_id": "j1", "account_id": "cash", "debit_cents": "7",
        "owner_id": "ann"}), code="hook_rejected")
    assert totals(site, "j1") == (10000, 10000)


# --- the composers ----------------------------------------------------------------


def test_the_machine_composer_still_drafts_writes_lines_and_posts(tmp_path, monkeypatch):
    """Every booking handler (payments, stock, expenses, bank resolution)
    goes through compose_posted_journal: a draft, its lines, then the move
    to posted. The lock applies to the row as STORED, and the stored row is
    a draft until that last write."""
    site = books_site(tmp_path, monkeypatch)

    result = object_finance.compose_posted_journal(
        site.data, generated_from="payments/p1", date="2026-03-10", description="Payment p1",
        lines=[{"account_id": "cash", "debit_cents": 2500, "credit_cents": 0},
               {"account_id": "revenue", "debit_cents": 0, "credit_cents": 2500}],
        owner_id="ann", actor="system_books")

    assert result["ok"] and result["posted"] is True
    stored = site.get("fin_journals", result["journal_id"])
    assert (stored["status"], stored["debit_total_cents"], stored["credit_total_cents"]) == (
        "posted", "2500", "2500")
    again = object_finance.compose_posted_journal(
        site.data, generated_from="payments/p1", date="2026-03-10", description="Payment p1",
        lines=[{"account_id": "cash", "debit_cents": 2500, "credit_cents": 0},
               {"account_id": "revenue", "debit_cents": 0, "credit_cents": 2500}],
        owner_id="ann", actor="system_books")
    assert "already composed" in again["skipped"]


# --- reads fail closed --------------------------------------------------------------


def unreadable(result):
    """The hook answers 503 for a read it could not make, and the server
    relays it (object_server._apply_before_write_hook), so the client sees
    something to retry rather than a bad request."""
    got, body = result
    assert got == 503 and body.get("code") == "hook_rejected", (got, body)
    assert "could not be read" in body["error"], body


def test_the_period_lock_refuses_when_the_closed_periods_cannot_be_read(tmp_path, monkeypatch):
    """object_finance.closed_period_for answered None -- "not closed" --
    when its read failed, so the one gate on settled books opened exactly
    when it could not see. Both hooks now ask strictly."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "d2025", "2025-06-10", post=False)
    closed_year(site)

    with failing_reads("fin_closed_periods", "object_finance.py") as fired:
        unreadable(site.put("fin_journals", "d2025", "ann", {"description": "tidied"}))
        unreadable(site.delete("fin_journals", "d2025", "ann"))
        unreadable(site.put("fin_journal_lines", "d2025-dr", "ann", {"debit_cents": "1"}))
        unreadable(site.delete("fin_journal_lines", "d2025-cr", "ann"))
        unreadable(site.post("fin_journals", "ann", {"id": "new", "date": "2025-07-01",
                                                     "description": "backdated"}))
    must(fired and set(fired) == {"closed_period_for"}, f"the failure fired in {fired}")

    assert site.get("fin_journals", "d2025")["description"] == "sale"
    assert totals(site, "d2025") == (10000, 10000)
    assert not site.exists("fin_journals", "new")
