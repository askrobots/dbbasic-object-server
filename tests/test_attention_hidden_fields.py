"""A declared attention count must not be derived from a field its viewer
cannot read, through the real app with enforcement on.

`object_attention.count` checked that the viewer may read each ROW, then
evaluated `where`, sums, ages and detail parts on the whole row. A support
agent who may read every ticket but not its `salary_band` or `amount_cents`
(a rule's field list) or its `due_on` (hidden in the schema) was shown

- "Band A tickets: 2", a count of rows by the value of the hidden field;
- "400.00 outstanding", the hidden field summed;
- "1 in band A, oldest due 30 days ago", a sentence about two hidden fields.

With enforcement on each row is now judged as the viewer may read it. With
enforcement off the record API serves every field, and nothing changes.
"""

import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import object_access
import object_attention
from scripts.try_package import Sandbox

REPO = Path(__file__).resolve().parents[1]
RECORDS = "/collections/tickets/records"

OWN_ROWS = {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update", "delete"], "collection": "tickets",
            "row_filter": {"owner_id": "$user_id"}, "reason": "own tickets"}
SUPPORT = {"effect": "allow", "principal": "role:support", "actions": ["read"],
           "collection": "tickets",
           "fields": ["id", "title", "owner_id", "status", "due_on", "bonus_cents"],
           "reason": "support sees every ticket, not the salary band or the amount"}
LEAD = {"effect": "allow", "principal": "role:lead", "actions": ["read"],
        "collection": "tickets", "reason": "a lead sees every ticket, whole"}

ATTENTION = [
    # a count whose `where` names a hidden field
    {"id": "band_a", "label": "Band A tickets", "path": "/tickets",
     "collection": "tickets", "where": {"status": "open", "salary_band": "A"}},
    # ... and one whose hidden-field condition a missing value would satisfy
    {"id": "not_band_z", "label": "Not band Z", "path": "/tickets",
     "collection": "tickets",
     "where": {"status": "open", "salary_band": {"op": "ne", "value": "Z"}}},
    # a sum over a hidden field
    {"id": "open_amount", "label": "Open tickets", "path": "/tickets",
     "collection": "tickets", "where": {"status": "open"},
     "detail": {"op": "sum", "field": "amount_cents", "format": "cents",
                "show_zero": True, "text": "{value} outstanding"}},
    # detail sentences about hidden fields, beside one about a visible field
    {"id": "open_detail", "label": "Open tickets, in detail", "path": "/tickets",
     "collection": "tickets", "where": {"status": "open"},
     "detail": [
         {"op": "count", "where": {"salary_band": "A"}, "show_zero": True,
          "text": "{value} in band A"},
         {"op": "count", "where": {"salary_band": {"op": "ne", "value": "A"}},
          "text": "some outside band A"},
         {"op": "max_age_days", "field": "due_on", "text": "oldest due {value} days ago"},
         {"op": "count", "where": {"title": "Printer"}, "text": "{value} about the printer"}]},
    # a field hidden row by row (from the row's owner, in the schema)
    {"id": "open_bonus", "label": "Open bonuses", "path": "/tickets",
     "collection": "tickets", "where": {"status": "open"},
     "detail": {"op": "sum", "field": "bonus_cents", "text": "{value} in bonuses"}},
]


def _packages(root):
    shutil.copytree(REPO / "packages" / "app-nav", root / "app-nav")
    pkg = root / "tickets"
    (pkg / "schemas").mkdir(parents=True)
    (pkg / "permissions").mkdir()
    (pkg / "dbbasic-package.json").write_text(json.dumps({
        "id": "tickets", "name": "Tickets", "version": "0.1.0",
        "dependencies": ["app-nav"],
        "schemas": [{"collection": "tickets", "path": "schemas/tickets.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
        "attention": ATTENTION}))
    (pkg / "schemas" / "tickets.json").write_text(json.dumps({
        "name": "tickets", "version": 1,
        "fields": [{"name": "id"}, {"name": "title", "type": "text"},
                   {"name": "status", "type": "text"},
                   {"name": "salary_band", "type": "text"},
                   {"name": "amount_cents", "type": "text"},
                   {"name": "bonus_cents", "type": "text", "permissions": {"owner": "hidden"}},
                   {"name": "due_on", "type": "text",
                    "permissions": {"role:support": "hidden"}},
                   {"name": "owner_id", "type": "text"}]}))
    (pkg / "permissions" / "rules.json").write_text(json.dumps({"rules": [OWN_ROWS, SUPPORT, LEAD]}))
    return root


def _day(days_ago):
    return (datetime.now(timezone.utc).astimezone().date() - timedelta(days=days_ago)).isoformat()


def _box(tmp_path, enforce):
    sandbox = Sandbox(["app-nav", "tickets"], packages_dir=_packages(tmp_path), enforce=enforce)
    sandbox.__enter__()
    sandbox.add_user("ann")
    sandbox.add_user("sam", roles=["support"])
    sandbox.add_user("lee", roles=["lead"])
    sandbox.add_user("ada", roles=["admin"])
    for row in (
        {"title": "Printer", "status": "open", "salary_band": "A", "amount_cents": "10000",
         "bonus_cents": "5", "due_on": _day(30), "owner_id": "ann"},
        {"title": "Laptop", "status": "open", "salary_band": "A", "amount_cents": "30000",
         "bonus_cents": "7", "due_on": _day(3), "owner_id": "lee"},
        {"title": "Badge", "status": "open", "salary_band": "B", "amount_cents": "2500",
         "bonus_cents": "11", "due_on": "", "owner_id": "bob"},
        {"title": "Chair", "status": "closed", "salary_band": "A", "amount_cents": "999",
         "bonus_cents": "13", "due_on": _day(90), "owner_id": "ann"},
    ):
        status, body = sandbox.call("admin", "POST", RECORDS, row)
        assert status == 201, body
    return sandbox


@pytest.fixture
def box(tmp_path):
    sandbox = _box(tmp_path, True)
    yield sandbox
    sandbox.__exit__(None, None, None)


@pytest.fixture
def open_box(tmp_path):
    sandbox = _box(tmp_path, False)
    yield sandbox
    sandbox.__exit__(None, None, None)


def _attention(box, user):
    """{id: (count, detail)} of the non-zero queues the nav shows `user`."""
    status, body = box.call(user, "GET", "/objects/action_nav_entries")
    assert status == 200, body
    return {row["id"]: (row["count"], row["detail"]) for row in body["attention"]}


WHOLE = {
    "band_a": (2, ""),
    "not_band_z": (3, ""),
    "open_amount": (3, "425.00 outstanding"),
    "open_detail": (3, "2 in band A, some outside band A, oldest due 30 days ago, "
                       "1 about the printer"),
    "open_bonus": (3, "23 in bonuses"),
}


def test_premise_sam_reads_every_ticket_but_not_these_fields(box):
    status, body = box.call("sam", "GET", RECORDS)
    assert status == 200 and len(body["records"]) == 4
    for record in body["records"]:
        assert not {"salary_band", "amount_cents", "due_on"} & set(record)


def test_a_viewer_who_reads_every_field_sees_the_whole_queue(box):
    assert _attention(box, "ada") == WHOLE


def test_a_count_whose_where_names_a_hidden_field_counts_nothing(box):
    shown = _attention(box, "sam")
    # Zero queues are not listed. `ne` on a field that is not there would
    # have matched every row: a condition on a hidden field is false instead.
    assert "band_a" not in shown and "not_band_z" not in shown


def test_a_sum_over_a_hidden_field_is_not_shown_not_even_as_zero(box):
    assert _attention(box, "sam")["open_amount"] == (3, "")


def test_detail_parts_about_hidden_fields_are_left_out_and_the_rest_kept(box):
    count, detail = _attention(box, "sam")["open_detail"]
    assert (count, detail) == (3, "1 about the printer")
    for told in ("band", "due", "30"):
        assert told not in detail


def test_a_field_hidden_on_some_rows_adds_nothing_from_those_rows(box):
    # bonus_cents is hidden from a ticket's owner: lee, who otherwise reads
    # every field of every ticket, owns the one with 7.
    assert _attention(box, "lee") == {**WHOLE, "open_bonus": (3, "16 in bonuses")}
    # ann reads only her own open ticket, and not its bonus.
    assert _attention(box, "ann") == {
        "band_a": (1, ""), "not_band_z": (1, ""), "open_amount": (1, "100.00 outstanding"),
        "open_detail": (1, "1 in band A, oldest due 30 days ago, 1 about the printer"),
        "open_bonus": (1, "")}


def test_with_enforcement_off_the_same_declarations_are_unchanged(open_box):
    """Off (or audit-only) no field is redacted anywhere, so the counts are
    the row-level ones they always were, for sam as for an admin."""
    assert _attention(open_box, "sam") == WHOLE
    assert _attention(open_box, "ada") == WHOLE


def test_an_unknown_mode_counts_nothing(box, monkeypatch):
    def unknown():
        raise RuntimeError("mode unknown")
    monkeypatch.setattr(object_access, "enforcement_enabled", unknown)
    rows = object_attention.rows_for({"user_id": "ada", "roles": ["admin"]}, base_dir=box.data_dir)
    assert {(row["count"], row["detail"]) for row in rows} == {("0", "")}
