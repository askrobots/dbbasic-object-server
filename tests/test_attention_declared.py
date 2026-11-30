"""A declared attention count: `collection` + `where`, counted for the viewer.

Ten packages shipped a Python object whose whole job was "count the rows
of one collection in a waiting state". The declaration says that instead,
and these are the properties that make it safe to say:

- `where` is the permission row-filter language and nothing else, plus one
  documented operator (`older_than_days`). A bare list is refused rather
  than given a meaning row filters do not give it.
- the count is over the rows the VIEWER may read, through the permission
  engine (object_access), and fails closed: no identity, no policy, no
  grant all count nothing.
- it reads the queue through the field index, never the whole collection:
  a declaration without a literal equality is refused at install.
- the rollup never computes it, and a global number a replaced provider
  left behind in attention_counts is neither shown nor kept.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

import object_access
import object_attention
import object_daemon
import object_packages
import object_permission_store
import object_records

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "claims", "row_filter": {"owner_id": "$user_id"}},
        {"effect": "allow", "principal": "role:manager", "actions": ["read"],
         "collection": "claims"},
    ],
}

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _stamp(days_ago, hours=0):
    return (NOW - timedelta(days=days_ago, hours=hours)).isoformat()


@pytest.fixture
def box(tmp_path):
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "claims.json").write_text(json.dumps({
        "name": "claims", "fields": [
            {"name": "id"}, {"name": "owner_id"}, {"name": "status"},
            {"name": "amount_cents"}, {"name": "opened_on"}, {"name": "created_at"}]}))
    object_permission_store.replace_policy(POLICY, data)
    rows = [
        {"id": "c1", "owner_id": "ann", "status": "waiting", "amount_cents": "125000",
         "opened_on": "2026-11-01"},
        {"id": "c2", "owner_id": "ann", "status": "waiting", "amount_cents": "50",
         "opened_on": "2026-11-28"},
        {"id": "c3", "owner_id": "bob", "status": "waiting", "amount_cents": "oops",
         "opened_on": ""},
        {"id": "c4", "owner_id": "bob", "status": "done", "amount_cents": "999"},
    ]
    for row in rows:
        object_records.create_collection_record("claims", row, base_dir=data)
    return data


def declare(**overrides):
    entry = {"collection": "claims", "where": {"status": "waiting"}}
    entry.update(overrides)
    return {"collection": entry["collection"],
            "where": object_attention.parse_where(entry["where"]),
            "detail": object_attention.parse_detail(entry.get("detail"))}


def count_for(box, identity, **overrides):
    access = object_access.Access(identity, base_dir=box)
    return object_attention.count(declare(**overrides), access, base_dir=box, now=NOW)


ADMIN = {"user_id": "ops", "roles": ["admin"]}
MANAGER = {"user_id": "meg", "roles": ["manager"]}
ANN = {"user_id": "ann"}
NOBODY = {"user_id": "zed"}


# --- the vocabulary ----------------------------------------------------------

@pytest.mark.parametrize("where, message", [
    ({}, "non-empty"),
    ({"status": ["a", "b"]}, "membership"),
    ({"status": {"op": "like", "value": "a"}}, "unknown op"),
    ({"status": {"op": "in", "value": "a"}}, "list of strings"),
    ({"created_at": {"op": "older_than_days", "value": "7"}}, "whole number"),
    ({"amount": {"op": "gte", "value": "3"}}, "literal equality"),
    ({"owner_id": "$user_id"}, "literal equality"),
    ({"bad field": "x"}, "invalid field"),
])
def test_a_where_outside_the_row_filter_language_is_refused(where, message):
    with pytest.raises(object_attention.InvalidDeclarationError, match=message):
        object_attention.parse_where(where)


def test_a_where_is_exactly_what_a_row_filter_accepts():
    where = object_attention.parse_where({
        "status": {"op": "in", "value": ["waiting", ""]},
        "owner_id": "$user_id",
        "amount": [{"op": "gte", "value": 3}, {"op": "lt", "value": "10"}],
        "created_at": {"op": "older_than_days", "value": 7},
    })
    assert where["amount"] == [{"op": "gte", "value": "3"}, {"op": "lt", "value": "10"}]


@pytest.mark.parametrize("detail, message", [
    ({"op": "avg", "text": "{value}"}, "op must be"),
    ({"op": "sum", "text": "{value}"}, "field"),
    ({"op": "count", "text": "no placeholder"}, "{value}"),
    ({"op": "count", "text": "{value} of {total}"}, "no placeholder"),
    ({"op": "count", "format": "cents", "text": "{value}"}, "format"),
    ({"op": "count", "text": "{value}", "colour": "red"}, "unknown keys"),
])
def test_a_detail_that_could_not_render_is_refused(detail, message):
    with pytest.raises(object_attention.InvalidDeclarationError, match=message):
        object_attention.parse_detail(detail)


# --- the viewer --------------------------------------------------------------

def test_an_admin_counts_every_waiting_row(box):
    assert count_for(box, ADMIN)["count"] == 3


def test_a_manager_with_a_collection_grant_counts_every_waiting_row(box):
    assert count_for(box, MANAGER)["count"] == 3


def test_a_member_counts_only_the_rows_they_may_read(box):
    assert count_for(box, ANN)["count"] == 2
    assert count_for(box, {"user_id": "bob"})["count"] == 1


def test_someone_with_no_grant_counts_nothing(box):
    assert count_for(box, NOBODY) == {"count": 0, "detail": ""}


@pytest.mark.parametrize("identity", [None, {}, {"user_id": ""}])
def test_no_identity_counts_nothing(box, identity):
    assert count_for(box, identity)["count"] == 0


def test_an_unreadable_policy_counts_nothing_even_for_an_admin(box):
    (box / "permissions" / "policy.json").write_text("{not json")
    assert count_for(box, ADMIN)["count"] == 0


def test_the_viewer_variable_is_how_a_queue_says_my_own(box):
    """No `scope` switch: "my rows" is `$user_id`, resolved for the viewer
    by the same function that resolves it in a row filter."""
    mine = {"status": "waiting", "owner_id": "$user_id"}
    assert count_for(box, ADMIN, where=mine)["count"] == 0
    assert count_for(box, MANAGER, where=mine)["count"] == 0
    assert count_for(box, ANN, where=mine)["count"] == 2


def test_a_collection_that_is_not_installed_counts_zero(box):
    assert count_for(box, ADMIN, collection="nothing_here")["count"] == 0


def test_the_rows_are_read_through_the_index_not_the_whole_collection(box, monkeypatch):
    seen = {}
    real = object_records.read_collection_records_for_plan

    def spy(collection, groups, **kwargs):
        rows, narrowed = real(collection, groups, **kwargs)
        seen.update(groups=groups, narrowed=narrowed, rows=len(rows))
        return rows, narrowed

    monkeypatch.setattr(object_records, "read_collection_records_for_plan", spy)
    object_records.read_collection_records("claims", base_dir=box)  # warm the cache
    assert count_for(box, ADMIN)["count"] == 3
    assert seen["groups"] == (((("status", frozenset({"waiting"})),),),)
    assert seen["narrowed"] is True and seen["rows"] == 3


# --- the detail --------------------------------------------------------------

def test_a_sum_in_cents_is_integer_arithmetic_and_skips_unparseable_cells(box):
    detail = {"op": "sum", "field": "amount_cents", "format": "cents",
              "text": "{value} waiting"}
    assert count_for(box, ADMIN, detail=detail)["detail"] == "1,250.50 waiting"
    assert count_for(box, ANN, detail=detail)["detail"] == "1,250.50 waiting"
    # bob's only waiting row has an unparseable amount: zero, so no sentence
    assert count_for(box, {"user_id": "bob"}, detail=detail)["detail"] == ""


def test_the_dollars_format_is_the_one_the_runner_printed():
    assert object_attention._format(125050, "dollars") == "$1250.50"
    assert object_attention._format(-5, "dollars") == "-$0.05"
    assert object_attention._format(-5, "cents") == "-0.05"
    assert object_attention._format(5400, "hours") == "1.5"


def test_parts_join_and_a_zero_part_is_left_out_unless_asked_for(box):
    detail = [{"op": "count", "text": "{value} waiting"},
              {"op": "count", "where": {"status": "nope"}, "text": "{value} odd"},
              {"op": "count", "where": {"status": "nope"}, "text": "{value} shown",
               "show_zero": True}]
    assert count_for(box, ADMIN, detail=detail)["detail"] == "3 waiting, 0 shown"


def test_older_than_days_ages_a_date_in_calendar_days(box):
    today = NOW.astimezone().date()
    object_records.update_collection_record(
        "claims", "c2", {"opened_on": (today - timedelta(days=7)).isoformat()}, base_dir=box)
    object_records.update_collection_record(
        "claims", "c3", {"opened_on": (today - timedelta(days=6)).isoformat()}, base_dir=box)
    stale = {"op": "count", "where": {"opened_on": {"op": "older_than_days", "value": 7}},
             "text": "{value} over a week"}
    # c1 (weeks ago) and c2 (exactly seven days); c3 is six days
    assert count_for(box, ADMIN, detail=stale)["detail"] == "2 over a week"


def test_older_than_days_ages_a_datetime_in_elapsed_days_and_an_empty_one_not_at_all(tmp_path):
    rows = [{"created_at": _stamp(7)}, {"created_at": _stamp(6, hours=23)},
            {"created_at": _stamp(30).replace("+00:00", "Z")},
            {"created_at": _stamp(9).replace("+00:00", "")},   # naive reads as UTC
            {"created_at": ""}, {"created_at": "garbage"}]
    compiled = object_attention._split_where(object_attention.parse_where(
        {"created_at": {"op": "older_than_days", "value": 7}}, require_equality=False))
    matched = [row for row in rows if object_attention._matches(
        row, compiled, None, now=NOW, today=NOW.date())]
    assert len(matched) == 3


def test_max_age_names_the_oldest_and_ignores_undated_and_future_rows(box):
    oldest = {"op": "max_age_days", "field": "opened_on", "text": "oldest {value} days"}
    today = NOW.astimezone().date()
    expected = (today - datetime(2026, 11, 1).date()).days
    assert count_for(box, ADMIN, detail=oldest)["detail"] == f"oldest {expected} days"
    # bob's waiting row has no date: no age, so no sentence at all
    assert count_for(box, {"user_id": "bob"}, detail=oldest)["detail"] == ""


# --- the manifest and the registry -------------------------------------------

def _normalize(entry):
    base = {"id": "claims_waiting", "label": "Claims", "path": "/claims"}
    return object_packages._normalize_attention([{**base, **entry}], package_id="app-demo")


def test_a_declared_entry_normalizes_to_canonical_json():
    [entry] = _normalize({"collection": "claims", "where": {"status": "waiting"},
                          "detail": {"op": "count", "text": "{value} waiting"}})
    assert entry["object_id"] == ""
    assert entry["where"] == '{"status":"waiting"}'
    assert json.loads(entry["detail"]) == [{"op": "count", "text": "{value} waiting"}]


@pytest.mark.parametrize("entry, message", [
    ({"collection": "claims", "where": {"status": "w"}, "object_id": "system_x"}, "both"),
    ({"object_id": "system_x", "where": {"status": "w"}}, "needs a collection"),
    ({"collection": "claims"}, "non-empty"),
    ({"collection": "claims", "where": {"status": ["w"]}}, "membership"),
    ({"collection": "Bad-Name", "where": {"status": "w"}}, "Invalid package attention collection"),
])
def test_a_declaration_that_could_not_work_is_refused_in_the_manifest(entry, message):
    with pytest.raises(object_packages.InvalidPackageManifestError, match=message):
        _normalize(entry)


def _sources_box(box):
    schema = json.loads(
        (object_packages.Path(object_packages.__file__).parent
         / "packages" / "app-nav" / "schemas" / "attention_sources.json").read_text())
    (box / "schemas" / "attention_sources.json").write_text(json.dumps(schema))
    counts = json.loads(
        (object_packages.Path(object_packages.__file__).parent
         / "packages" / "app-nav" / "schemas" / "attention_counts.json").read_text())
    (box / "schemas" / "attention_counts.json").write_text(json.dumps(counts))
    [entry] = _normalize({"collection": "claims", "where": {"status": "waiting"},
                          "nav_id": "claims", "group": "Work",
                          "detail": {"op": "count", "text": "{value} waiting"}})
    object_records.create_collection_record("attention_sources", {
        "id": entry["id"], "package": "app-demo", "operator_muted": "false",
        **{k: entry[k] for k in object_packages._ATTENTION_PACKAGE_FIELDS}}, base_dir=box)
    return entry


def test_rows_for_counts_a_declared_source_for_the_viewer(box):
    _sources_box(box)
    [row] = object_attention.rows_for(ANN, base_dir=box, now=NOW)
    assert (row["id"], row["label"], row["path"], row["count"], row["detail"]) == (
        "claims_waiting", "Claims", "/claims", "2", "2 waiting")
    assert object_attention.rows_for(ADMIN, base_dir=box, now=NOW)[0]["count"] == "3"
    assert object_attention.rows_for(NOBODY, base_dir=box, now=NOW)[0]["count"] == "0"
    assert object_attention.rows_for({}, base_dir=box, now=NOW) == []


def test_a_global_number_left_by_a_replaced_provider_is_not_shown(box):
    _sources_box(box)
    object_records.create_collection_record("attention_counts", {
        "id": "claims_waiting", "source_id": "claims_waiting", "label": "Claims",
        "path": "/claims", "count": "40", "detail": "everybody's"}, base_dir=box)
    rows = object_attention.rows_for(NOBODY, base_dir=box, now=NOW)
    assert [(row["id"], row["count"]) for row in rows] == [("claims_waiting", "0")]


def test_a_muted_declared_source_is_not_counted(box):
    _sources_box(box)
    object_records.update_collection_record(
        "attention_sources", "claims_waiting", {"operator_muted": "true"}, base_dir=box)
    assert object_attention.rows_for(ADMIN, base_dir=box, now=NOW) == []


def test_a_hand_broken_declaration_is_left_out_not_shown_as_a_number(box):
    _sources_box(box)
    object_records.update_collection_record(
        "attention_sources", "claims_waiting", {"where": "{not json"}, base_dir=box)
    assert object_attention.rows_for(ADMIN, base_dir=box, now=NOW) == []


def test_the_rollup_never_counts_a_declared_source_and_removes_its_old_number(box, monkeypatch):
    _sources_box(box)
    object_records.create_collection_record("attention_counts", {
        "id": "claims_waiting", "source_id": "claims_waiting", "count": "40"}, base_dir=box)
    monkeypatch.setenv(object_daemon.ATTENTION_INTERVAL_ENV, "0")
    result = object_daemon.process_attention(base_dir=box)
    assert result == {"sources": 1, "counted": 0, "failed": 0, "muted": 0, "declared": 1}
    assert object_records.read_collection_records("attention_counts", base_dir=box) == []


def test_every_shipped_declaration_parses_and_counts_on_an_empty_box(tmp_path):
    """Each declaration in the tree normalizes, and counts zero (not an
    error) where its collection is not installed."""
    root = object_packages.Path(object_packages.__file__).parent / "packages"
    access = object_access.Access(ADMIN, base_dir=tmp_path)
    found = 0
    for manifest in sorted(root.glob("*/dbbasic-package.json")):
        payload = json.loads(manifest.read_text())
        for entry in object_packages._normalize_attention(
                payload.get("attention", []), package_id=payload["id"]):
            if not entry["collection"]:
                continue
            found += 1
            declaration = object_attention.declaration_from_source(entry)
            assert object_attention.count(declaration, access, base_dir=tmp_path) == {
                "count": 0, "detail": ""}
    assert found >= 8


def shipped_count(package_id, attention_id, base_dir, identity=ADMIN):
    """What a shipped declaration counts on `base_dir` for `identity` (an
    admin by default, i.e. the whole queue) -- the helper the package tests
    use where they used to call the provider object's COUNT."""
    root = object_packages.Path(object_packages.__file__).parent / "packages"
    manifest = json.loads((root / package_id / "dbbasic-package.json").read_text())
    [entry] = [entry for entry in object_packages._normalize_attention(
        manifest["attention"], package_id=package_id) if entry["id"] == attention_id]
    access = object_access.Access(identity, base_dir=base_dir)
    return object_attention.count(object_attention.declaration_from_source(entry),
                                  access, base_dir=base_dir)
