"""Approved and billed time: a settled entry stays put, and the people and
the writer who are supposed to move it still can.

tests/test_findings_money_gates.py holds the reproductions (an approved
24000-cent entry, and a billed one, deleted by the person who logged
them). This file is the rest of the change: `time_logs` declares
`locked_when` on approved/billed -- the same allow-list the hook carries
(status, invoice_id, notes), now inside the write lock, for every writer,
and covering DELETE.
"""

import json

import pytest

import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    PACKAGES, build_site, fresh_handler_index, ok, timers_site,
)


def refused(result, *, code, status=409):
    got, body = result
    assert got == status and body.get("code") == code, (got, body)
    return body


# --- time logs ---------------------------------------------------------------------


def test_the_time_log_lock_is_the_only_statement_of_the_freeze():
    """The freeze used to be stated twice (the hook's allow-list and the
    schema's `locked_when`) and a test held the two together. The hook's copy
    is gone: it ran before the lock, never saw a delete or a storage-level
    writer. The schema's rule is the whole of it."""
    schema = json.loads((PACKAGES / "app-timers" / "schemas" / "time_logs.json").read_text())
    (rule,) = schema["locked_when"]
    hook = (PACKAGES / "app-timers" / "objects" / "hook" / "time_logs.py").read_text()

    assert rule["when"] == {"status": ["approved", "billed"]}
    assert rule.get("allow_delete") is not True
    assert "_ALLOWED_AFTER_APPROVAL" not in hook
    assert sorted(rule["except"]) == ["invoice_id", "notes", "status"]


def test_a_draft_or_rejected_time_log_can_still_be_deleted_by_its_owner(tmp_path, monkeypatch):
    """The lock is about settled entries. A mistaken draft, and an entry a
    manager sent back, are still the owner's to remove."""
    site = timers_site(tmp_path, monkeypatch)
    ok(site.post("time_logs", "ann", {"id": "t2", "started_at": "2026-07-02T09:00:00Z",
                                      "ended_at": "2026-07-02T10:00:00Z",
                                      "duration_seconds": "3600", "billable": "true"}), "draft")
    ok(site.post("time_logs", "ann", {"id": "t3", "started_at": "2026-07-03T09:00:00Z",
                                      "ended_at": "2026-07-03T10:00:00Z",
                                      "duration_seconds": "3600", "billable": "true"}), "another")
    ok(site.put("time_logs", "t3", "ann", {"status": "submitted"}), "submit")
    ok(site.put("time_logs", "t3", "bob", {"status": "rejected"}), "reject")

    ok(site.delete("time_logs", "t2", "ann"), "delete a draft")
    ok(site.delete("time_logs", "t3", "ann"), "delete a rejected entry")
    assert [row["id"] for row in site.rows("time_logs")] == ["t1"]


def test_nobody_deletes_approved_time_not_the_manager_and_not_the_admin_token(tmp_path, monkeypatch):
    site = timers_site(tmp_path, monkeypatch)

    refused(site.delete("time_logs", "t1", "ann"), code="record_locked")
    body = refused(site.delete("time_logs", "t1", "admin"), code="record_locked")
    assert "compensating entry" in body["error"]
    # bob (a manager) holds read and update on time_logs, not delete: the
    # permission layer answers him before the lock is asked.
    status, _ = site.delete("time_logs", "t1", "bob")
    assert status == 403

    assert site.get("time_logs", "t1")["amount_cents"] == "24000"


def test_approved_time_still_takes_a_note_and_a_rejection(tmp_path, monkeypatch):
    """What the `except` list is for: a note, and the manager changing
    their mind. Rejecting unlocks the entry; the lock is judged by the
    stored row, so unlocking and editing are two writes."""
    site = timers_site(tmp_path, monkeypatch)

    ok(site.put("time_logs", "t1", "ann", {"notes": "client call, see ticket 88"}), "note")
    status, body = site.put("time_logs", "t1", "bob",
                            {"status": "rejected", "duration_seconds": "60"})
    assert status == 409 and site.get("time_logs", "t1")["duration_seconds"] == "7200", body

    ok(site.put("time_logs", "t1", "bob", {"status": "rejected"}), "reject")
    ok(site.put("time_logs", "t1", "ann", {"status": "draft"}), "back to draft")
    ok(site.put("time_logs", "t1", "ann", {"duration_seconds": "3600"}), "now editable")
    assert site.get("time_logs", "t1")["duration_seconds"] == "3600"


def test_the_invoice_generator_still_bills_approved_time_through_the_except_fields(
        tmp_path, monkeypatch):
    """action_generate_tm_invoice writes {"status": "billed", "invoice_id"}
    onto approved entries at the storage level. Nobody is exempt from
    locked_when, so that write has to fit inside `except` -- and it does.
    The same writer cannot reach past it."""
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-projects", "app-tasks", "app-timers",
                       "app-invoices"],
                      users=("ann", "bob"), roles={"bob": ["manager"]})
    ok(site.post("rate_cards", "bob", {"id": "rc1", "label": "Standard",
                                       "hourly_rate_cents": "12000", "valid_from": "2026-01-01"}),
       "rate card")
    ok(site.post("time_logs", "ann", {"id": "t1", "started_at": "2026-07-01T09:00:00Z",
                                      "ended_at": "2026-07-01T11:00:00Z",
                                      "duration_seconds": "7200", "billable": "true"}), "time log")
    ok(site.put("time_logs", "t1", "ann", {"status": "submitted"}), "submit")
    ok(site.put("time_logs", "t1", "bob", {"status": "approved"}), "approve")
    ok(site.post("invoices", "ann", {"id": "inv-77", "number": "INV-77", "customer_name": "Acme"}),
       "the invoice the hours go on")

    billed = object_records.update_collection_record(
        "time_logs", "t1", {"status": "billed", "invoice_id": "inv-77"},
        base_dir=site.data, actor="generate_tm_invoice")
    assert (billed["status"], billed["invoice_id"], billed["amount_cents"]) == (
        "billed", "inv-77", "24000")

    with pytest.raises(object_records.RecordLockedError):
        object_records.update_collection_record(
            "time_logs", "t1", {"amount_cents": "1"}, base_dir=site.data,
            actor="generate_tm_invoice")
    with pytest.raises(object_records.RecordLockedError):
        object_records.delete_collection_record("time_logs", "t1", base_dir=site.data,
                                                actor="some_cleanup")
    assert site.get("time_logs", "t1")["amount_cents"] == "24000"
