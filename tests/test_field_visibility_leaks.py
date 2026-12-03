"""Field visibility, through the HTTP app with enforcement on.

A caller must not learn, by any answer, the value of a field that a GET of
the same row by the same caller hides. Each test here reproduced a way to do
it before the fix:

- a list filter on a field that is filterable for the collection as a whole
  but redacted on some rows (an own-rows rule with no field list beside a
  role rule with one) answered "this row's hidden value is X" by whether the
  row came back;
- a create, update or delete answered with the stored row, so a field the
  caller's own GET hides (a rule's `denied_fields`, a role rule's field
  list, a schema-hidden field) came back in the write's answer, and a caller
  who may write a row but not read it got the whole row;
- a list decided which rows to return at one reading of the clock and how
  to redact them at another, so a rule whose window closed in between let
  the row through and then redacted nothing;
- app-worker's profile_comments.status was `public: hidden`, hidden from
  every caller (the author and the admin token too).
"""

import json
from datetime import datetime, timedelta, timezone

import pytest

import object_permissions
import object_server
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


# 2. a write answers with what the writer's own GET shows ---------------------

OWN_NO_MEMO = dict(OWN_ROWS, denied_fields=["memo"])


def test_write_answers_leave_out_a_field_the_writers_get_hides(box_with):
    box = box_with(OWN_NO_MEMO)
    status, body = box.call("ann", "POST", RECORDS, {"title": "a", "memo": "mine to write"})
    assert status == 201, body
    assert "memo" not in body["record"]
    assert body["record"]["title"] == "a"
    path = f"{RECORDS}/{body['record']['id']}"
    assert box.call("admin", "PUT", path, {"memo": "staff only: refund refused"})[0] == 200

    status, got = box.call("ann", "GET", path)
    assert status == 200 and "memo" not in got["record"]

    status, body = box.call("ann", "PUT", path, {"title": "b"})
    assert status == 200, body
    assert body["record"] == {**got["record"], "title": "b"}
    # The rev is still the one a GET gives, over the full stored row.
    assert body["_rev"] == box.call("ann", "GET", path)[1]["_rev"]

    status, body = box.call("ann", "DELETE", path)
    assert status == 200, body
    assert body["deleted"] is True
    assert "memo" not in body["record"]
    assert body["record"]["title"] == "b"


def test_write_answers_keep_every_field_for_the_admin_token(box_with):
    box = box_with(OWN_NO_MEMO)
    status, body = box.call("admin", "POST", RECORDS, {"title": "a", "owner_id": "ann", "memo": "m"})
    assert status == 201 and body["record"]["memo"] == "m"


SUPPORT_EDITS = {"effect": "allow", "principal": "role:support", "actions": ["read", "update"],
                 "collection": "tickets", "fields": ["id", "title", "owner_id"],
                 "reason": "support retitles any ticket, without seeing the salary band"}


def test_update_answer_follows_a_role_rules_field_list(box_with):
    box = box_with(OWN_ROWS, SUPPORT_EDITS)
    status, body = box.call("ann", "POST", RECORDS, {"title": "a", "salary_band": "A"})
    path = f"{RECORDS}/{body['record']['id']}"
    status, body = box.call("sam", "PUT", path, {"title": "retitled"})
    assert status == 200, body
    assert body["record"] == {"id": body["record"]["id"], "title": "retitled", "owner_id": "ann"}


WRITE_ONLY = {"effect": "allow", "principal": "role:clerk", "actions": ["create", "update", "delete"],
              "collection": "tickets", "on_behalf": True,
              "reason": "a clerk files and fixes tickets for others, and cannot read them back"}


def test_write_without_read_answers_with_the_id_only(box_with):
    """The owner fallback lets a row's owner read it, so the clerk writes
    rows owned by someone else: allowed to write them, not to read them."""
    box = box_with(WRITE_ONLY)
    box.add_user("cleo", roles=["clerk"])
    status, body = box.call("cleo", "POST", RECORDS, {"title": "a", "owner_id": "ann", "salary_band": "A"})
    assert status == 201, body
    record_id = body["record"]["id"]
    assert body["record"] == {"id": record_id}
    path = f"{RECORDS}/{record_id}"
    assert box.call("cleo", "GET", path)[0] in (403, 404)

    status, body = box.call("cleo", "PUT", path, {"title": "b"})
    assert status == 200, body
    assert body["record"] == {"id": record_id}
    assert "_rev" not in body

    status, body = box.call("cleo", "DELETE", path)
    assert status == 200, body
    assert body["record"] == {"id": record_id} and body["deleted"] is True


def test_update_answer_leaves_out_a_schema_field_hidden_from_the_owner(box_with):
    box = box_with(OWN_ROWS)
    status, body = box.call("admin", "POST", RECORDS, {"title": "a", "owner_id": "ann", "flag": "watch"})
    path = f"{RECORDS}/{body['record']['id']}"
    status, body = box.call("ann", "PUT", path, {"title": "b"})
    assert status == 200, body
    assert "flag" not in body["record"]


# 3. one clock reading per request --------------------------------------------

WINDOW_CLOSES = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
SUPPORT_UNTIL_NOON = dict(SUPPORT, expires_at="2026-12-03T12:00:00Z",
                          reason="support covers the morning shift, not the salary band")


class _Clock:
    """A wall clock that reads one second before the window closes until
    `late` is set, and one second after from then on."""
    late = False

    @classmethod
    def read(cls):
        return WINDOW_CLOSES + timedelta(seconds=1 if cls.late else -1)


def _fake_datetime(clock):
    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.read()
    return FakeDatetime


def test_a_list_reads_the_clock_once(box_with, monkeypatch):
    """The window of the only rule that lets sam read ann's ticket closes
    while the list runs: between deciding which rows to return and
    redacting them. Read the clock twice and the row was let through by the
    rule, then redacted by a decision that found no rule -- and so removed
    no field. One reading: the row is returned as the rule shows it."""
    box = box_with(OWN_ROWS, SUPPORT_UNTIL_NOON)
    _seed_bands(box)
    clock = type("Clock", (_Clock,), {"late": False})
    fake = _fake_datetime(clock)
    monkeypatch.setattr(object_permissions, "datetime", fake)
    monkeypatch.setattr(object_server, "datetime", fake)
    redact = object_server._redact_records_for_permission

    def redact_after_the_window(*args, **kwargs):
        clock.late = True
        return redact(*args, **kwargs)

    monkeypatch.setattr(object_server, "_redact_records_for_permission", redact_after_the_window)
    status, body = box.call("sam", "GET", RECORDS)
    assert status == 200, body
    rows = {r["title"]: r for r in body["records"]}
    assert "salary_band" not in rows["ann's"]
    assert rows["sam's"]["salary_band"] == "C"


# 4. app-worker profile_comments.status: the thread_comments grant ------------

COMMENTS = "/collections/profile_comments/records"


def test_profile_comment_status_follows_the_thread_comments_grant():
    with Sandbox(["app-worker"]) as box:
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("mo", roles=["moderator"])
        status, profile = box.call("admin", "POST", "/collections/profiles/records",
                                   {"owner_id": "pat", "display_name": "Pat", "slug": "pat"})
        assert status == 201, profile
        status, body = box.call("ann", "POST", COMMENTS,
                                {"profile_id": profile["record"]["id"], "content": "hi"})
        assert status == 201, body
        path = f"{COMMENTS}/{body['record']['id']}"
        assert body["record"]["status"] == "pending"   # the author's write answer says so

        # The author reads it: their pending comment says it is pending.
        status, body = box.call("ann", "GET", path)
        assert (status, body["record"]["status"]) == (200, "pending")
        status, body = box.call("ann", "GET", COMMENTS)
        assert [r.get("status") for r in body["records"]] == ["pending"]
        # ... but may not set it: no approving your own comment.
        status, body = box.call("ann", "PUT", path, {"status": "approved"})
        assert status == 403 and body["denied_fields"] == ["status"]
        # Somebody else signed in, and a visitor, do not see a pending comment.
        assert box.call("bob", "GET", path)[0] == 404
        assert box.call(None, "GET", path)[0] == 404
        # The admin token reads the row; status stays hidden from it, as it is
        # on thread_comments (only the author and moderators are named).
        status, body = box.call("admin", "GET", path)
        assert status == 200 and "status" not in body["record"]
