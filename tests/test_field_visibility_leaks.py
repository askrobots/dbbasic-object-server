"""Field visibility, through the HTTP app with enforcement on.

A caller must not learn, by any answer, the value of a field that a GET of
the same row by the same caller hides. Each test here reproduced a way to do
it before the fix:

- a list filter on a field that is filterable for the collection as a whole
  but redacted on some rows (an own-rows rule with no field list beside a
  role rule with one) answered "this row's hidden value is X" by whether the
  row came back;
"""

import json

import pytest

from scripts.try_package import Sandbox

RECORDS = "/collections/tickets/records"

OWN_ROWS = {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update", "delete"], "collection": "tickets",
            "row_filter": {"owner_id": "$user_id"},
            "reason": "people manage their own tickets"}
SUPPORT = {"effect": "allow", "principal": "role:support", "actions": ["read"],
           "collection": "tickets", "fields": ["id", "title", "owner_id"],
           "reason": "support sees every ticket, not the salary band"}


def _package(root, rules):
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
                   {"name": "salary_band", "type": "text"},
                   {"name": "grade", "type": "integer"},
                   {"name": "memo", "type": "text"},
                   # Hidden from the row's owner only: shown on others' rows.
                   {"name": "flag", "type": "text", "permissions": {"owner": "hidden"}},
                   {"name": "owner_id", "type": "text"}]}))
    (pkg / "permissions" / "rules.json").write_text(json.dumps({"rules": rules}))
    return root


@pytest.fixture()
def box_with(tmp_path):
    boxes = []

    def make(*rules):
        assert not boxes, "one box per test: a Sandbox sets process environment"
        box = Sandbox(["tickets"], packages_dir=_package(tmp_path, list(rules)))
        box.__enter__()
        boxes.append(box)
        box.add_user("ann")
        box.add_user("sam", roles=["support"])
        return box

    yield make
    for box in boxes:
        box.__exit__(None, None, None)


def _titles(body):
    return sorted(r["title"] for r in body["records"])


# 1. a list filter is not a value oracle --------------------------------------

def _seed_bands(box):
    assert box.call("ann", "POST", RECORDS, {"title": "ann's", "salary_band": "A", "grade": 7})[0] == 201
    assert box.call("sam", "POST", RECORDS, {"title": "sam's", "salary_band": "C", "grade": 2})[0] == 201


def test_list_hides_the_field_the_filter_would_probe(box_with):
    box = box_with(OWN_ROWS, SUPPORT)
    _seed_bands(box)
    status, body = box.call("sam", "GET", RECORDS)
    assert status == 200
    rows = {r["title"]: r for r in body["records"]}
    assert "salary_band" not in rows["ann's"]
    assert rows["sam's"]["salary_band"] == "C"


@pytest.mark.parametrize("query", [
    "salary_band=A", "salary_band=B", "salary_band.ne=B", "salary_band.in=A,B",
    "grade.gte=5", "grade.lt=5",
])
def test_filter_never_matches_a_row_where_the_field_is_hidden(box_with, query):
    box = box_with(OWN_ROWS, SUPPORT)
    _seed_bands(box)
    status, body = box.call("sam", "GET", f"{RECORDS}?{query}")
    assert status == 200, body
    assert "ann's" not in _titles(body)


def test_filter_still_matches_where_the_field_is_readable(box_with):
    box = box_with(OWN_ROWS, SUPPORT)
    _seed_bands(box)
    status, body = box.call("sam", "GET", f"{RECORDS}?salary_band=C")
    assert (status, _titles(body)) == (200, ["sam's"])
    # A field readable on every row filters every row, as before.
    status, body = box.call("sam", "GET", f"{RECORDS}?title=ann's")
    assert (status, _titles(body)) == (200, ["ann's"])
    assert body["total"] == 1


def test_admin_token_filter_unchanged(box_with):
    box = box_with(OWN_ROWS, SUPPORT)
    _seed_bands(box)
    status, body = box.call("admin", "GET", f"{RECORDS}?salary_band=A")
    assert (status, _titles(body)) == (200, ["ann's"])


READ_ALL = {"effect": "allow", "principal": "registered", "actions": ["read"],
            "collection": "tickets", "reason": "everyone signed in reads every ticket"}


def test_filter_on_a_schema_field_hidden_from_the_owner(box_with):
    """The schema hides `flag` from a row's owner and from nobody else, so
    the collection-level check finds it filterable; on the caller's own
    row it is hidden, and the filter must not answer for it there."""
    box = box_with(OWN_ROWS, READ_ALL)
    status, body = box.call("admin", "POST", RECORDS, {"title": "ann's", "owner_id": "ann", "flag": "watch"})
    assert status == 201, body
    status, body = box.call("ann", "GET", RECORDS)
    assert "flag" not in body["records"][0]
    for query in ("flag=watch", "flag.ne=calm"):
        status, body = box.call("ann", "GET", f"{RECORDS}?{query}")
        assert (status, body["records"]) == (200, []), query
    # sam is not the owner: the field is his to read, and to filter on.
    status, body = box.call("sam", "GET", f"{RECORDS}?flag=watch")
    assert (status, _titles(body)) == (200, ["ann's"])
