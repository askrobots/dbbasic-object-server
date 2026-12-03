"""Notifications, emails and the activity feed must not tell a user about a
field they cannot read, through the real app with enforcement on.

A user who may read a ticket but not its `salary_band` (a rule's field list)
or `subject` (a schema field hidden from the row's owner) used to learn of
the field anyway:

- a notify rule rendered its template from the whole row, so a notification
  to that user carried the value;
- a rule whose `match` names the field fired only when the value matched, so
  getting it at all was the answer;
- an update that changed only that field still notified, saying "something
  changed";
- the signed-in user's /api/activity entry took its title from the whole
  snapshot of the row, hidden field included.
"""

import json
import shutil
from pathlib import Path

import pytest

import object_daemon
import object_identity
import object_records
from scripts.try_package import Sandbox
from test_object_server import request as http_request

REPO = Path(__file__).resolve().parents[1]
RECORDS = "/collections/tickets/records"

OWN_ROWS = {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update", "delete"], "collection": "tickets",
            "row_filter": {"owner_id": "$user_id"}, "reason": "own tickets"}
SUPPORT = {"effect": "allow", "principal": "role:support", "actions": ["read"],
           "collection": "tickets", "fields": ["id", "title", "owner_id", "status"],
           "reason": "support sees every ticket, not the salary band"}


def _packages(root):
    for name in ("app-tasks", "app-projects", "app-collab", "app-notify"):
        shutil.copytree(REPO / "packages" / name, root / name)
    pkg = root / "tickets"
    (pkg / "schemas").mkdir(parents=True)
    (pkg / "permissions").mkdir()
    (pkg / "dbbasic-package.json").write_text(json.dumps({
        "id": "tickets", "name": "Tickets", "version": "0.1.0",
        "schemas": [{"collection": "tickets", "path": "schemas/tickets.json"}],
        "permissions": [{"path": "permissions/rules.json"}]}))
    (pkg / "schemas" / "tickets.json").write_text(json.dumps({
        "name": "tickets", "version": 1,
        "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                   {"name": "status", "type": "text"},
                   {"name": "salary_band", "type": "text"},
                   {"name": "memo", "type": "text"},
                   {"name": "subject", "type": "text", "permissions": {"owner": "hidden"}},
                   {"name": "owner_id", "type": "text"}]}))
    (pkg / "permissions" / "rules.json").write_text(json.dumps({"rules": [OWN_ROWS, SUPPORT]}))
    return root


@pytest.fixture(params=[True], ids=["enforcing"])
def box(tmp_path, request):
    sandbox = Sandbox(["tickets", "app-notify"], packages_dir=_packages(tmp_path), enforce=request.param)
    sandbox.__enter__()
    sandbox.add_user("ann")
    sandbox.add_user("sam", roles=["support"])
    yield sandbox
    sandbox.__exit__(None, None, None)


def _rule(box, name, recipients, channels, match=""):
    object_records.create_collection_record("notify_rules", {
        "name": name, "enabled": "true", "event_pattern": "tickets.record.updated",
        "match": match, "recipients": json.dumps(recipients), "suppress_self": "true",
        "channels": json.dumps(channels)}, base_dir=box.data_dir, actor="admin")


def _ticket(box, **fields):
    row = {"title": "Printer", "status": "open", "salary_band": "A", "owner_id": "ann"}
    row.update(fields)
    status, body = box.call("admin", "POST", RECORDS, row)
    assert status == 201, body
    return body["record"]["id"]


def _notes(box):
    return object_records.read_collection_records("notifications", base_dir=box.data_dir)


def _pass(box):
    object_daemon.process_notifications(base_dir=box.data_dir)  # first call stamps the cursor
    return object_daemon.process_notifications


def test_premise_sam_cannot_read_the_band(box):
    tid = _ticket(box)
    status, body = box.call("sam", "GET", f"{RECORDS}/{tid}")
    assert status == 200 and "salary_band" not in body["record"]


def test_notification_body_does_not_carry_a_field_the_recipient_cannot_read(box):
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam"]},
          [{"channel": "in_app", "body_template": "{title} ({status}) band={salary_band}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"status": "closed", "salary_band": "Z"})[0] == 200
    run(base_dir=box.data_dir)
    bodies = [n["body"] for n in _notes(box)]
    assert bodies == ["Printer (closed) band="]


def test_update_of_only_a_hidden_field_notifies_nobody(box):
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam"]},
          [{"channel": "in_app", "body_template": "{title} changed"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"salary_band": "Z"})[0] == 200
    run(base_dir=box.data_dir)
    assert _notes(box) == []


def test_match_on_a_hidden_field_does_not_fire_for_a_reader_who_cannot_see_it(box):
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam"]},
          [{"channel": "in_app", "body_template": "matched"}],
          match=json.dumps({"salary_band": "Z"}))
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"salary_band": "Z", "status": "closed"})[0] == 200
    run(base_dir=box.data_dir)
    assert _notes(box) == []


def test_email_does_not_carry_a_hidden_field_or_fire_on_it(box, monkeypatch):
    import object_notify
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam"]},
          [{"channel": "email", "subject_template": "{title} {salary_band}",
            "body_template": "band {salary_band}"}])
    rule = next(r for r in object_records.read_collection_records("notify_rules", base_dir=box.data_dir)
                if r["name"] == "r")
    after = {"id": tid, "title": "Printer", "status": "closed", "salary_band": "Z", "owner_id": "ann"}
    change = {"collection": "tickets", "action": "update", "record_id": tid, "actor": "admin",
              "changed_fields": ["status", "salary_band"], "after": after}
    intents = object_notify.email_intents_for_change(rule, change, base_dir=box.data_dir)
    assert [(i["subject"], i["body"]) for i in intents] == [("Printer ", "band ")]
    change["changed_fields"] = ["salary_band"]
    assert object_notify.email_intents_for_change(rule, change, base_dir=box.data_dir) == []


def test_recipient_who_may_read_the_row_still_gets_it(box):
    """The owner reads the whole row (the own-rows rule has no field list)."""
    tid = _ticket(box)
    _rule(box, "r", {"mode": "owner"}, [{"channel": "in_app", "body_template": "band {salary_band}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"salary_band": "Z"})[0] == 200
    run(base_dir=box.data_dir)
    assert [n["body"] for n in _notes(box)] == ["band Z"]


def test_recipient_with_no_read_on_the_row_gets_nothing(box):
    box.add_user("bob")
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["bob", "ghost"]},
          [{"channel": "in_app", "body_template": "{title}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"title": "Scanner"})[0] == 200
    run(base_dir=box.data_dir)
    assert _notes(box) == []


def test_unreadable_policy_delivers_nothing(box):
    tid = _ticket(box)
    _rule(box, "r", {"mode": "owner"}, [{"channel": "in_app", "body_template": "{title}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"title": "Scanner"})[0] == 200
    (box.data_dir / "permissions").mkdir(exist_ok=True)
    import object_permission_store
    object_permission_store.policy_path(box.data_dir).write_text("{not json")
    run(base_dir=box.data_dir)
    assert _notes(box) == []


def test_activity_title_is_not_taken_from_a_field_the_caller_cannot_read(box):
    """ann owns the row but `subject` is hidden from the owner; her own edit of
    another field must not put the subject in her feed."""
    tid = _ticket(box, title="", subject="layoff list")
    status, body = box.call("ann", "GET", f"{RECORDS}/{tid}")
    assert status == 200 and "subject" not in body["record"]
    assert box.call("ann", "PUT", f"{RECORDS}/{tid}", {"memo": "hello"})[0] == 200
    token = object_identity.create_session({"user_id": "ann"}, base_dir=box.data_dir)["token"]
    status, _, body = http_request("/api/activity", headers=[("authorization", f"Bearer {token}")])
    assert status == 200
    assert "layoff list" not in json.dumps(body)
    assert [e["record_id"] for e in body["activity"]] == [tid]


# Delivery follows the record API's mode (object_access.enforcement_enabled) ----

@pytest.fixture()
def open_box(tmp_path):
    sandbox = Sandbox(["tickets", "app-notify"], packages_dir=_packages(tmp_path), enforce=False)
    sandbox.__enter__()
    sandbox.add_user("ann")
    sandbox.add_user("sam", roles=["support"])
    yield sandbox
    sandbox.__exit__(None, None, None)


def test_not_enforcing_delivers_as_before(open_box):
    """With enforcement off the record API serves sam every field, so nothing
    is withheld: the whole row renders, a hidden-field-only update notifies,
    and a recipient id with no user row still gets its notification."""
    box = open_box
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam", "nobody-by-that-name"]},
          [{"channel": "in_app", "body_template": "{title} band={salary_band}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"salary_band": "Z"})[0] == 200
    run(base_dir=box.data_dir)
    assert sorted((n["user_id"], n["body"]) for n in _notes(box)) == [
        ("nobody-by-that-name", "Printer band=Z"), ("sam", "Printer band=Z")]


def test_mode_that_cannot_be_determined_delivers_nothing(box, monkeypatch):
    import object_access
    tid = _ticket(box)
    _rule(box, "r", {"mode": "users", "user_ids": ["sam"]},
          [{"channel": "in_app", "body_template": "{title}"}])
    run = _pass(box)
    assert box.call("admin", "PUT", f"{RECORDS}/{tid}", {"title": "Scanner"})[0] == 200

    def broken():
        raise OSError("settings unreadable")
    monkeypatch.setattr(object_access, "enforcement_enabled", broken)
    run(base_dir=box.data_dir)
    assert _notes(box) == []
