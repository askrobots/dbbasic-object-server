"""A scan sent in through intake points only at books its sender may update.

scans.entity_id declares relation.requires update (app-intake 0.5.2), and
the record API enforces it. action_scan_ingest writes the scan itself,
below that API, and copied entity_id from the request body unchecked.

Measured before the fix, with enforcement on and off: any signed-in user
could POST /objects/action_scan_ingest {"text": ..., "entity_id": <another
user's entity>} and get a 200; the scan stored that pointer, and
action_confirm_scan carried it onto the draft expense, which an approver's
approval posts as a journal in that entity's books. A nonexistent id was a
500 carrying a traceback, after the document's bytes had been stored, so
a 200 against a 500 told the caller which entity ids exist.

Now the action asks the record API's own question (object_access.
Access.relation_refusal, the one implementation object_server uses too)
before it stores anything: an entity the caller may not see and one that
does not exist get the same 400, and nothing is written.
"""

from __future__ import annotations

import pytest
from test_findings_access_control import _json, _text, make_site  # noqa: F401

import object_execution
import object_records
from test_document_intake import INTAKE_OBJECTS, RUNTIME


def _box(make_site, monkeypatch, mode):
    site = make_site("app-intake", "app-finance", "app-entities")
    users = {name: site.user(name) for name in ("alice", "bob")}
    site.create("entities", {"id": "e-alice", "name": "Alice Books", "owner_id": "alice"})
    site.create("entities", {"id": "e-bob", "name": "Bob Books", "owner_id": "bob"})
    if mode == "off":
        monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    return site, users


def _stored(site, user):
    folder = site.data / "user_files" / user
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _ingest(site, headers, entity_id, text="CAFE\nTOTAL 8.99\n"):
    return site.execute("action_scan_ingest", {"text": text, "entity_id": entity_id}, headers)


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_ingest_cannot_point_a_scan_at_books_the_caller_may_not_update(
        make_site, monkeypatch, mode):
    site, users = _box(make_site, monkeypatch, mode)
    hidden = _ingest(site, users["bob"], "e-alice")
    missing = _ingest(site, users["bob"], "e-nobody", text="OTHER\nTOTAL 1.00\n")

    assert hidden.status == 400, _text(hidden)
    assert missing.status == 400, _text(missing)
    # One answer for "not yours" and "not there", the same words the record
    # API gives: no oracle for which entity ids exist.
    assert _json(hidden)["error"] == ("Record field 'entity_id' references a missing "
                                      "record: entities/e-alice")
    assert _json(missing)["error"] == ("Record field 'entity_id' references a missing "
                                       "record: entities/e-nobody")
    assert set(_json(hidden)) == set(_json(missing))
    assert "Traceback" not in _text(missing)
    assert site.rows("scans") == []
    assert _stored(site, "bob") == []          # refused before any bytes were stored


def test_the_record_api_gives_the_same_answer(make_site, monkeypatch):
    site, users = _box(make_site, monkeypatch, "enforced")
    api = site.call("/collections/scans/records", "POST",
                    {"filename": "x", "entity_id": "e-alice"}, users["bob"])
    action = _ingest(site, users["bob"], "e-alice")
    assert (api.status, _json(api)["error"]) == (action.status, _json(action)["error"])


def test_nothing_reaches_an_expense_in_somebody_elses_books(make_site, monkeypatch):
    """The chain the pointer bought: ingest, read, confirm into a draft
    expense whose entity_id is another user's books."""
    site, users = _box(make_site, monkeypatch, "enforced")
    assert _ingest(site, users["bob"], "e-alice").status == 400
    assert site.execute("system_scan_processor", {"engine": "text"}, site.admin).status == 200
    for row in site.rows("scans"):
        site.execute("action_confirm_scan", {"scan_id": row["id"], "amount_cents": "899"},
                     users["bob"])
    assert not [row for row in site.rows("expenses") if row.get("entity_id") == "e-alice"]


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_a_scan_may_point_at_the_callers_own_books(make_site, monkeypatch, mode):
    site, users = _box(make_site, monkeypatch, mode)
    response = _ingest(site, users["bob"], "e-bob")
    assert response.status == 200, _text(response)
    scan_id = _json(response)["scan_id"]
    row = site.row("scans", scan_id)
    assert (row["owner_id"], row["entity_id"], row["file_id"]) == ("bob", "e-bob", f"scan-{scan_id}")
    assert _stored(site, "bob") == [f"scan-{scan_id}"]

    unpointed = _ingest(site, users["bob"], "", text="NO ENTITY\nTOTAL 2.00\n")
    assert unpointed.status == 200, _text(unpointed)
    assert site.row("scans", _json(unpointed)["scan_id"])["entity_id"] == ""


def test_an_admin_may_point_a_scan_at_any_books(make_site, monkeypatch):
    site, _users = _box(make_site, monkeypatch, "enforced")
    response = site.execute("action_scan_ingest",
                            {"text": "TOTAL 1.00", "owner_id": "alice", "entity_id": "e-alice"},
                            site.admin)
    assert response.status == 200, _text(response)
    assert site.row("scans", _json(response)["scan_id"])["entity_id"] == "e-alice"


def test_an_in_process_call_with_no_identity_names_no_books(make_site, monkeypatch):
    """No `_identity` is an in-process caller, which may name its owner but
    is anonymous to the permission engine: it may not point at books."""
    site, _users = _box(make_site, monkeypatch, "enforced")
    result = object_execution.execute_object(
        RUNTIME, object_execution.ObjectExecutionRequest(
            "action_scan_ingest", method="POST",
            payload={"text": "TOTAL 3.00", "owner_id": "alice", "entity_id": "e-alice"}),
        roots=[INTAKE_OBJECTS]).result
    assert result["status"] == 400, result
    assert object_records.read_collection_records("scans", base_dir=site.data) == []
