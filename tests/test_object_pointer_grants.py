"""Objects that write a request's pointer below the record API ask its question.

Two shipped objects copied an id from the request onto a row whose schema
declares ``relation.requires``, without asking whether the caller may act
on what it names. The record API asks (object_access.relation_refusal);
these objects write through object_records, below it.

Measured before the fix, with enforcement on and off, as any registered
user:

- ``POST /timers/start {"task_id": <another user's private task>}``
  (site_timer_actions) answered 200 and stored a running time_log pointing
  at that task; a task id that does not exist answered 500 with a
  traceback, so the pair told the caller which task ids exist.
- ``action_confirm_scan {"project_id": <another user's project>}`` put a
  draft expense on that project (billable by default, which is what
  generate_tm_invoice collects). And it carried ``entity_id`` from the
  scan: a scan written before action_scan_ingest checked that pointer
  keeps whatever it was given, so confirming it planted the expense in
  another user's books.

Neither could ask ``object_access.Access.relation_refusal`` then, because
Access did not resolve project or record-share grants: a project member or
a person a task is shared with, both allowed by the record API, would have
been refused. Access now resolves them with the server's own code, so the
objects ask the one question, before anything is written: another user's
record and a missing one get the record API's one 400, never a 500, and a
member and a sharee are still allowed.
"""

from __future__ import annotations

import pytest
from test_findings_access_control import _json, _text, make_site  # noqa: F401

import object_identity
import object_records
import object_schemas


def _missing(field, target, value):
    return f"Record field '{field}' references a missing record: {target}/{value}"


def _users(site, *names):
    return {name: site.user(name) for name in names}


def _grants(site, tasks=True):
    """alice owns a project, a task in it and a private task; carol is a
    member of the project, dave has the private task shared with him."""
    site.create("projects", {"id": "p-alice", "name": "Alice's", "owner_id": "alice"})
    site.create("project_access", {"project_id": "p-alice", "user_id": "carol",
                                   "permission": "read"})
    if not tasks:
        return
    site.create("tasks", {"id": "t-proj", "title": "In the project", "owner_id": "alice",
                          "project_id": "p-alice"})
    site.create("tasks", {"id": "t-alice", "title": "Private", "owner_id": "alice"})
    site.create("record_shares", {"collection": "tasks", "record_id": "t-alice",
                                  "user_id": "dave", "permission": "read",
                                  "granted_by": "alice"})


def _off(monkeypatch, mode):
    if mode == "off":
        monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")


# --- site_timer_actions: time_logs.task_id requires read -------------------------------------

def _timer_box(make_site, monkeypatch, mode):
    site = make_site("app-timers", "app-projects", "app-share")
    users = _users(site, "alice", "bob", "carol", "dave")
    _grants(site)
    _off(monkeypatch, mode)
    return site, users


def _start(site, headers, task_id):
    return site.execute("site_timer_actions", {"action": "start", "task_id": task_id}, headers)


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_a_timer_cannot_point_at_a_task_the_caller_may_not_read(make_site, monkeypatch, mode):
    site, users = _timer_box(make_site, monkeypatch, mode)
    own = _start(site, users["bob"], "")              # a running timer the refusals must not stop
    assert own.status == 200, _text(own)

    hidden = _start(site, users["bob"], "t-alice")
    missing = _start(site, users["bob"], "t-nobody")

    assert hidden.status == 400, _text(hidden)
    assert missing.status == 400, _text(missing)
    assert _json(hidden)["error"] == _missing("task_id", "tasks", "t-alice")
    assert _json(missing)["error"] == _missing("task_id", "tasks", "t-nobody")
    assert set(_json(hidden)) == set(_json(missing))
    assert "Traceback" not in _text(missing)
    rows = site.rows("time_logs")
    assert [row["task_id"] for row in rows] == [""]
    assert rows[0]["is_running"] == "true"            # refused before anything was written


def test_the_timer_answers_what_the_record_api_answers(make_site, monkeypatch):
    site, users = _timer_box(make_site, monkeypatch, "enforced")
    for task_id in ("t-alice", "t-nobody"):
        api = site.call("/collections/time_logs/records", "POST",
                        {"task_id": task_id, "owner_id": "bob"}, users["bob"])
        action = _start(site, users["bob"], task_id)
        assert (api.status, _json(api)["error"]) == (action.status, _json(action)["error"])


@pytest.mark.parametrize("mode", ["enforced", "off"])
@pytest.mark.parametrize("who,task_id", [
    ("alice", "t-alice"),           # owner
    ("carol", "t-proj"),            # project member
    ("dave", "t-alice"),            # sharee
])
def test_whoever_may_read_the_task_may_still_time_it(make_site, monkeypatch, mode, who, task_id):
    site, users = _timer_box(make_site, monkeypatch, mode)
    response = _start(site, users[who], task_id)
    assert response.status == 200, _text(response)
    row = _json(response)["time_log"]
    assert (row["owner_id"], row["task_id"], row["is_running"]) == (who, task_id, "true")


def test_an_admin_may_time_any_task(make_site, monkeypatch):
    site, _users_ = _timer_box(make_site, monkeypatch, "enforced")
    admin = site.user("root", roles=["admin"])
    assert _start(site, admin, "t-alice").status == 200


# --- action_confirm_scan: expenses.project_id requires read, entity_id update ----------------

def _intake_box(make_site, monkeypatch, mode):
    site = make_site("app-intake", "app-finance", "app-entities", "app-projects")
    users = _users(site, "alice", "bob", "carol")
    _grants(site, tasks=False)
    site.create("entities", {"id": "e-alice", "name": "Alice Books", "owner_id": "alice"})
    site.create("entities", {"id": "e-bob", "name": "Bob Books", "owner_id": "bob"})
    _off(monkeypatch, mode)
    return site, users


def _extracted_scan(site, headers, text="CAFE\nTOTAL 8.99\n", entity_id=""):
    response = site.execute("action_scan_ingest", {"text": text, "entity_id": entity_id}, headers)
    assert response.status == 200, _text(response)
    assert site.execute("system_scan_processor", {"engine": "text"}, site.admin).status == 200
    return _json(response)["scan_id"]


def _confirm(site, headers, scan_id, **fields):
    return site.execute("action_confirm_scan",
                        {"scan_id": scan_id, "amount_cents": "899", **fields}, headers)


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_confirm_cannot_put_an_expense_on_a_project_the_caller_may_not_read(
        make_site, monkeypatch, mode):
    site, users = _intake_box(make_site, monkeypatch, mode)
    scan_id = _extracted_scan(site, users["bob"])

    hidden = _confirm(site, users["bob"], scan_id, project_id="p-alice")
    missing = _confirm(site, users["bob"], scan_id, project_id="p-nobody")
    preview = _confirm(site, users["bob"], scan_id, project_id="p-alice", preview=True)

    for response, value in ((hidden, "p-alice"), (missing, "p-nobody"), (preview, "p-alice")):
        assert response.status == 400, _text(response)
        assert _json(response)["error"] == _missing("project_id", "projects", value)
        assert "Traceback" not in _text(response)
    assert site.rows("expenses") == []
    assert site.row("scans", scan_id)["status"] == "extracted"


def test_confirm_answers_what_the_record_api_answers(make_site, monkeypatch):
    site, users = _intake_box(make_site, monkeypatch, "enforced")
    scan_id = _extracted_scan(site, users["bob"])
    for project_id in ("p-alice", "p-nobody"):
        api = site.call("/collections/expenses/records", "POST",
                        {"description": "x", "amount_cents": "1", "incurred_on": "2026-12-01",
                         "project_id": project_id},
                        users["bob"])
        action = _confirm(site, users["bob"], scan_id, project_id=project_id)
        assert (api.status, _json(api)["error"]) == (action.status, _json(action)["error"])


@pytest.mark.parametrize("mode", ["enforced", "off"])
def test_confirm_rechecks_the_entity_a_scan_was_stored_with(make_site, monkeypatch, mode):
    """A scan written before ingest checked entity_id (or by any writer
    below the record API) keeps the pointer it was given."""
    site, users = _intake_box(make_site, monkeypatch, mode)
    scan_id = _extracted_scan(site, users["bob"])
    object_records.update_collection_record("scans", scan_id, {"entity_id": "e-alice"},
                                            base_dir=site.data)

    response = _confirm(site, users["bob"], scan_id)
    assert response.status == 400, _text(response)
    assert _json(response)["error"] == _missing("entity_id", "entities", "e-alice")
    assert site.rows("expenses") == []


@pytest.mark.parametrize("mode", ["enforced", "off"])
@pytest.mark.parametrize("who,project_id", [
    ("alice", "p-alice"),           # owner
    ("carol", "p-alice"),           # project member
    ("bob", ""),                    # no project
])
def test_whoever_may_read_the_project_may_still_put_an_expense_on_it(
        make_site, monkeypatch, mode, who, project_id):
    site, users = _intake_box(make_site, monkeypatch, mode)
    scan_id = _extracted_scan(site, users[who], entity_id="e-bob" if who == "bob" else "")
    response = _confirm(site, users[who], scan_id, project_id=project_id)
    assert response.status == 200, _text(response)
    expense = site.row("expenses", _json(response)["expense_id"])
    assert (expense["owner_id"], expense["project_id"]) == (who, project_id)


# --- action_generate_tm_invoice: owner_id and customer_id from the body ----------------------
#
# Measured before: a manager's run with owner_id naming another user made
# that user the owner of the client invoice and its lines (200), with no
# owner_id the first billed entry's owner got it, and customer_id named any
# contact, a hidden and a missing one alike accepted.

def _tm_box(make_site):
    site = make_site("app-invoices", "app-timers", "app-projects", "app-contacts")
    users = _users(site, "dana", "eve")
    users["boss"] = site.user("boss", roles=["manager"])
    site.create("projects", {"id": "proj-acme", "name": "Acme", "owner_id": "boss"})
    site.create("contacts", {"id": "c-boss", "first_name": "Acme", "owner_id": "boss",
                             "email": "ap@acme.example", "linked_user_id": "acme"})
    # The customer's own sign-in, the account the contact is linked to by its
    # staff-set linked_user_id: who owns a T&M invoice since app-invoices 0.25.0
    # (the owner's decision B3a; the link, not the email, since 0.26.0).
    object_identity.create_user({"user_id": "acme", "email": "ap@acme.example",
                                 "status": "active"}, base_dir=site.data)
    site.create("contacts", {"id": "c-eve", "first_name": "Friend", "owner_id": "eve"})
    site.create("time_logs", {"id": "t1", "project_id": "proj-acme",
                              "started_at": "2026-06-15T09:00:00Z",
                              "ended_at": "2026-06-15T10:00:00Z",
                              "is_running": "false", "billable": "true",
                              "status": "approved", "duration_seconds": "3600",
                              "hourly_rate_cents": "15000", "amount_cents": "15000",
                              "owner_id": "dana"})
    return site, users


def _bill(site, headers, **fields):
    return site.execute("action_generate_tm_invoice",
                        {"project_id": "proj-acme", "through_date": "2026-06-30", **fields},
                        headers)


def test_a_managers_tm_invoice_is_the_customers_and_records_the_manager(make_site):
    site, users = _tm_box(make_site)
    response = _bill(site, users["boss"], customer_id="c-boss")
    assert response.status == 200, _text(response)
    (invoice,) = site.rows("invoices")
    assert (invoice["owner_id"], invoice["customer_id"], invoice["raised_by"]) == (
        "acme", "c-boss", "boss")
    assert {line["owner_id"] for line in site.rows("invoice_lines")} == {"acme"}


def test_a_manager_cannot_hand_the_invoice_to_somebody_else(make_site):
    site, users = _tm_box(make_site)
    response = _bill(site, users["boss"], owner_id="eve", customer_id="c-boss")
    assert response.status == 403, _text(response)
    assert _json(response)["field"] == "owner_id"
    assert site.rows("invoices") == [] and site.rows("invoice_lines") == []
    assert site.row("time_logs", "t1")["status"] == "approved"


def test_a_manager_cannot_bill_a_contact_they_may_not_read(make_site):
    site, users = _tm_box(make_site)
    hidden = _bill(site, users["boss"], customer_id="c-eve")
    missing = _bill(site, users["boss"], customer_id="c-nobody")
    for response, value in ((hidden, "c-eve"), (missing, "c-nobody")):
        assert response.status == 400, _text(response)
        assert _json(response)["error"] == _missing("customer_id", "contacts", value)
    assert site.rows("invoices") == []
    assert site.row("time_logs", "t1")["status"] == "approved"


def test_an_admin_may_raise_the_invoice_for_anybody(make_site):
    site, _users_ = _tm_box(make_site)
    response = _bill(site, site.admin, owner_id="eve", customer_id="c-eve")
    assert response.status == 200, _text(response)
    (invoice,) = site.rows("invoices")
    assert (invoice["owner_id"], invoice["customer_id"]) == ("eve", "c-eve")


# --- the rule: an invoice raised from hours is the customer's; raised_by names the manager ----

def _raised(make_site):
    """boss (manager) bills dana's hour to Acme; dana is neither raiser,
    customer nor manager."""
    site, users = _tm_box(make_site)
    assert _bill(site, users["boss"], customer_id="c-boss").status == 200
    (invoice,) = site.rows("invoices")
    (line,) = site.rows("invoice_lines")
    return site, users, invoice, line


def test_an_employee_whose_hours_were_billed_cannot_see_or_change_the_invoice(make_site):
    site, users, invoice, line = _raised(make_site)
    dana = users["dana"]
    assert (invoice["owner_id"], invoice["raised_by"]) == ("acme", "boss")
    for path in (f"/collections/invoices/records/{invoice['id']}",
                 f"/collections/invoice_lines/records/{line['id']}"):
        assert site.call(path, headers=dana).status in (403, 404)
        assert site.call(path, method="PUT", headers=dana,
                         payload={"notes": "mine now"}).status in (403, 404)
    listing = site.call("/collections/invoices/records", headers=dana)
    if listing.status == 200:
        assert invoice["id"] not in listing.body.decode()
    assert site.row("invoices", invoice["id"])["notes"] == invoice["notes"]
    assert site.row("invoice_lines", line["id"])["owner_id"] == "acme"


def test_an_admin_may_name_another_owner_for_the_invoice_and_its_lines(make_site):
    site, _users_ = _tm_box(make_site)
    assert _bill(site, site.admin, owner_id="eve").status == 200
    (invoice,) = site.rows("invoices")
    assert invoice["owner_id"] == "eve"
    assert {line["owner_id"] for line in site.rows("invoice_lines")} == {"eve"}


def test_the_raising_manager_may_regenerate_the_pay_link(make_site):
    site, users, invoice, _line = _raised(make_site)
    response = site.execute("action_regenerate_portal_link",
                            {"invoice_id": invoice["id"]}, users["boss"])
    assert response.status == 200, _text(response)
    assert site.row("invoices", invoice["id"])["portal_token"]
    # the billed employee is not the owner and may not
    refused = site.execute("action_regenerate_portal_link",
                           {"invoice_id": invoice["id"]}, users["dana"])
    assert refused.status == 403, _text(refused)



# --- only an admin moves an invoice, a line or a credit to another owner ---------------------
#
# Measured before: the billing manager's unconditional update grant let a PUT
# of {"owner_id": "eve"} hand any client's invoice (or one of its lines or
# credits) to eve, 200, with the lines left on the old owner. The record API
# now asks an owner change what a create naming that owner asks: an admin
# role or an on_behalf grant, and app-invoices grants on_behalf to nobody.

def _credited(make_site):
    site, users, invoice, line = _raised(make_site)
    site.create("invoices", {"id": "cn-1", "number": "CN-1", "doc_type": "credit_note",
                             "customer_name": "Acme", "owner_id": "boss"})
    site.create("invoice_credits", {"id": "cr-1", "credit_note_id": "cn-1",
                                    "invoice_id": invoice["id"], "amount_cents": "100",
                                    "applied_on": "2026-07-01", "owner_id": "boss"})
    return site, users, {"invoices": invoice["id"], "invoice_lines": line["id"],
                         "invoice_credits": "cr-1"}


def _record_path(collection, record_id):
    return f"/collections/{collection}/records/{record_id}"


@pytest.mark.parametrize("collection", ["invoices", "invoice_lines", "invoice_credits"])
def test_a_manager_cannot_move_an_invoice_its_lines_or_credits_to_another_owner(
        make_site, collection):
    site, users, ids = _credited(make_site)
    before = site.row(collection, ids[collection])
    for new_owner in ("eve", "dana"):
        response = site.call(_record_path(collection, ids[collection]), method="PUT",
                             headers=users["boss"], payload={"owner_id": new_owner})
        assert response.status == 403, _text(response)
        assert _json(response)["field"] == "owner_id"
    assert site.row(collection, ids[collection]) == before


@pytest.mark.parametrize("collection", ["invoices", "invoice_lines", "invoice_credits"])
def test_an_admin_may_move_an_invoice_its_lines_or_credits(make_site, collection):
    site, users, ids = _credited(make_site)
    olive = site.user("olive", roles=["admin"])
    for headers, new_owner in ((olive, "eve"), (site.admin, "dana")):
        response = site.call(_record_path(collection, ids[collection]), method="PUT",
                             headers=headers, payload={"owner_id": new_owner})
        assert response.status == 200, _text(response)
        assert site.row(collection, ids[collection])["owner_id"] == new_owner


def test_a_manager_may_put_the_whole_invoice_back_with_its_owner_unchanged(make_site):
    """Honest clients send back the record they read: an unchanged owner_id
    is no change of owner."""
    site, users, ids = _credited(make_site)
    path = _record_path("invoices", ids["invoices"])
    response = site.call(path, headers=users["boss"])
    assert response.status == 200, _text(response)
    record = _json(response)["record"]
    # A form leaves out what the server stamps (read-only and computed).
    schema = object_schemas.get_schema("invoices", base_dir=site.data)
    read_only = {field["name"] for field in schema["fields"]
                 if field.get("read_only") or field.get("computed")
                 or field.get("type") == "computed"}
    body = {key: value for key, value in record.items()
            if key not in read_only and not key.startswith("_")}
    body["notes"] = "corrected"
    response = site.call(path, method="PUT", headers=users["boss"], payload=body)
    assert response.status == 200, _text(response)
    stored = site.row("invoices", ids["invoices"])
    assert (stored["owner_id"], stored["notes"]) == ("acme", "corrected")
