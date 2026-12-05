"""Two schema rules a shop owner declares without a developer.

`set_on_create`: whoever may create the record sets the field once (a
deposit, a requested pickup date); after that the field's `permissions`
decide who may change it. Before it, field permissions applied to the
create too, so the rule could not be declared, and a `required` field
deadlocked: it had to be sent and could not be.

Date bounds: `validation.min` / `max` on a date or datetime field, a fixed
day or `today`, `today+N`, `today-N` (UTC, whole days). Before it, "a pickup
date must not be in the past" needed a hook.

Both are refused at schema load when they could be read two ways, and both
are judged where every surface already goes: `set_on_create` in the one
function that answers field permissions on a write, the bounds in
object_records beside `min` and `max`.
"""

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

import object_field_permissions
import object_import
import object_permissions
import object_records
import object_schemas
from scripts import new_package
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 5)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(object_records, "_today_utc", lambda: TODAY)


# --- date bounds: the declaration -----------------------------------------------


def _schema(validation, field_type="date", **field):
    return {"name": "orders", "fields": [
        {"name": "id"},
        {"name": "pickup", "type": field_type, "validation": validation, **field},
    ]}


@pytest.mark.parametrize("bound,parsed", [
    ("today", ("today", 0)),
    ("today+1", ("today", 1)),
    ("today-30", ("today", -30)),
    ("today+9999", ("today", 9999)),
    ("2026-01-31", ("date", date(2026, 1, 31))),
])
def test_the_grammar_of_a_date_bound(bound, parsed):
    assert object_schemas.parse_date_bound(bound) == parsed


@pytest.mark.parametrize("bound", [
    "Today", "TODAY", " today", "today ", "today + 1", "today+0", "today-0", "today+01",
    "today+10000", "today+1.5", "today+1d", "today+2w", "today+1m", "now", "tomorrow",
    "yesterday", "+1", "-30", "today+-1", "today++1", "2026-1-31", "2026/01/31", "20260131",
    "2026-02-30", "2026-13-01", "2026-01-31T00:00:00", "2026-01-31T00:00:00Z", "", 5, 0, 2.5,
    True, None, ["today"], {"today": 1},
], ids=repr)
def test_anything_outside_the_grammar_is_refused_at_load_naming_the_field(bound):
    """A bound the server could not read was judged at the first write, which
    then refused every value of the field: the owner found out from a
    customer."""
    with pytest.raises(ValueError, match=r"orders\.pickup validation.*min on a date field"):
        object_schemas.normalize_schema("orders", _schema({"min": bound}))
    with pytest.raises(ValueError, match="pickup"):
        object_schemas.normalize_declaration("orders", _schema({"max": bound}, "datetime"))


@pytest.mark.parametrize("field_type", ["text", "integer", "number", "currency", "boolean", "enum"])
@pytest.mark.parametrize("bound", ["today", "today+1", "2026-01-31"])
def test_a_date_bound_on_a_field_that_is_not_a_date_is_refused_at_load(field_type, bound):
    extra = {"enum": ["a"]} if field_type == "enum" else {}
    with pytest.raises(ValueError, match="pickup.*needs a date or datetime field"):
        object_schemas.normalize_schema("orders", _schema({"min": bound}, field_type, **extra))
    with pytest.raises(ValueError, match="pickup.*needs a date or datetime field"):
        object_schemas.check_declaration("orders", _schema({"max": bound}, field_type, **extra))


@pytest.mark.parametrize("validation", [
    {"min": "today+1", "max": "today"},
    {"min": "today", "max": "today-1"},
    {"min": "2026-02-01", "max": "2026-01-31"},
])
def test_date_bounds_that_leave_no_day_are_refused_at_load(validation):
    with pytest.raises(ValueError, match="pickup.*leave no value"):
        object_schemas.normalize_schema("orders", _schema(validation))


@pytest.mark.parametrize("validation", [
    {"min": "today", "max": "today"},                # today only
    {"min": "today", "max": "2030-01-01"},           # a relative and a fixed bound are not compared
    {"min": "2026-01-01", "max": "2026-01-01"},
])
def test_date_bounds_that_leave_a_day_load_and_survive_normalization(validation):
    schema = object_schemas.normalize_schema("orders", _schema(validation))
    assert schema["fields"][1]["validation"] == validation
    assert object_schemas.normalize_schema("orders", schema)["fields"] == schema["fields"]


def test_a_strict_bound_on_a_date_is_still_refused():
    """`exclusive_min` stays numeric: "after today" is `"min": "today+1"`."""
    with pytest.raises(ValueError, match="numeric"):
        object_schemas.normalize_schema("orders", _schema({"exclusive_min": "today"}))


def test_numeric_bounds_are_read_as_they_were():
    schema = object_schemas.normalize_schema("orders", _schema({"min": 1, "max": "20"}, "integer"))
    assert schema["fields"][1]["validation"] == {"min": 1, "max": "20"}


# --- date bounds: the write ------------------------------------------------------


@pytest.fixture(params=["classic", "append"])
def storage(request):
    return request.param


def stage(tmp_path, validation, field_type="date", storage=None, raw=False):
    data_dir = tmp_path / "data"
    schema = {"name": "orders", "version": 1, "fields": [
        {"name": "id"},
        {"name": "cake", "type": "text"},
        {"name": "pickup", "type": field_type, "validation": validation},
        {"name": "stamped", "type": "text", "read_only": True},
    ]}
    if storage:
        schema["storage"] = storage
    (data_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (data_dir / "schemas" / "orders.json").write_text(json.dumps(schema))
    return data_dir


def create(data_dir, record_id, **fields):
    return object_records.create_collection_record(
        "orders", {"id": record_id, **fields}, base_dir=data_dir, roots=[])


def update(data_dir, record_id, **changes):
    return object_records.update_collection_record(
        "orders", record_id, changes, base_dir=data_dir, roots=[])


def stored(data_dir):
    return {row["id"]: row for row in
            object_records.read_collection_records("orders", base_dir=data_dir, roots=[])}


def test_a_pickup_date_in_the_past_is_refused_on_create_and_nothing_is_written(tmp_path, storage):
    data_dir = stage(tmp_path, {"min": "today"}, storage=storage)
    with pytest.raises(object_records.InvalidRecordPayloadError) as refused:
        create(data_dir, "o1", pickup="2026-12-04")
    assert str(refused.value) == (
        "Record field 'pickup' must be on or after 2026-12-05 (today, UTC)")
    with pytest.raises(object_records.InvalidRecordPayloadError):
        create(data_dir, "o1", pickup="2001-02-28")
    assert stored(data_dir) == {}
    assert create(data_dir, "o1", pickup="2026-12-05")["pickup"] == "2026-12-05"   # inclusive
    assert create(data_dir, "o2", pickup="2027-01-01")["pickup"] == "2027-01-01"
    assert create(data_dir, "o3")["pickup"] == ""                                  # blank skips limits


def test_a_window_of_days_around_today(tmp_path):
    data_dir = stage(tmp_path, {"min": "today-2", "max": "today+3"})
    for day, allowed in [("2026-12-02", False), ("2026-12-03", True), ("2026-12-08", True),
                         ("2026-12-09", False)]:
        if allowed:
            create(data_dir, f"o-{day}", pickup=day)
        else:
            with pytest.raises(object_records.InvalidRecordPayloadError, match="on or (after|before)"):
                create(data_dir, f"o-{day}", pickup=day)
    with pytest.raises(object_records.InvalidRecordPayloadError) as refused:
        create(data_dir, "late", pickup="2026-12-09")
    assert str(refused.value) == (
        "Record field 'pickup' must be on or before 2026-12-08 (today+3, UTC)")


def test_today_is_read_from_the_clock_at_each_write(tmp_path, monkeypatch):
    data_dir = stage(tmp_path, {"min": "today"})
    create(data_dir, "o1", pickup="2026-12-05")
    monkeypatch.setattr(object_records, "_today_utc", lambda: date(2026, 12, 6))
    with pytest.raises(object_records.InvalidRecordPayloadError):
        create(data_dir, "o2", pickup="2026-12-05")


def test_today_is_the_utc_date(monkeypatch):
    monkeypatch.undo()
    from datetime import datetime, timezone
    before = datetime.now(timezone.utc).date()
    today = object_records._today_utc()
    assert before <= today <= datetime.now(timezone.utc).date()


def test_a_fixed_day_bounds_a_date(tmp_path):
    data_dir = stage(tmp_path, {"min": "2026-01-01", "max": "2026-12-31"})
    create(data_dir, "o1", pickup="2026-01-01")
    create(data_dir, "o2", pickup="2026-12-31")
    with pytest.raises(object_records.InvalidRecordPayloadError) as refused:
        create(data_dir, "o3", pickup="2025-12-31")
    assert str(refused.value) == "Record field 'pickup' must be on or after 2026-01-01"
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or before 2026-12-31"):
        create(data_dir, "o4", pickup="2027-01-01")


@pytest.mark.parametrize("value,allowed", [
    ("2026-12-05T00:00:00Z", True),
    ("2026-12-04T23:59:59Z", False),
    ("2026-12-04T23:59:59+00:00", False),
    ("2026-12-04T20:00:00-05:00", True),      # 01:00 on the 5th in UTC
    ("2026-12-05T01:00:00+02:00", False),     # 23:00 on the 4th in UTC
    ("2026-12-05T09:00:00", True),            # no offset: read as UTC
    ("2026-12-04T23:00:00", False),
    ("2026-12-05", True),                     # a datetime field accepts a date alone
    ("2026-12-04", False),
])
def test_a_datetime_is_compared_by_its_utc_day(tmp_path, value, allowed):
    data_dir = stage(tmp_path, {"min": "today"}, field_type="datetime")
    if allowed:
        assert create(data_dir, "o1", pickup=value)["pickup"] == value
    else:
        with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after 2026-12-05"):
            create(data_dir, "o1", pickup=value)


def test_an_old_record_whose_date_has_passed_can_still_be_edited(tmp_path, storage, monkeypatch):
    """The bound is asked of a value the write changes. Yesterday's order was
    in bounds when it was written; marking it collected must not be refused
    because its pickup date is now in the past, and neither must a form that
    sends the whole row back."""
    data_dir = stage(tmp_path, {"min": "today"}, storage=storage)
    create(data_dir, "o1", cake="carrot", pickup="2026-12-05")
    monkeypatch.setattr(object_records, "_today_utc", lambda: date(2026, 12, 20))

    assert update(data_dir, "o1", cake="vanilla")["cake"] == "vanilla"             # field not sent
    assert update(data_dir, "o1", cake="lemon", pickup="2026-12-05")["cake"] == "lemon"   # sent unchanged

    # Changing it is a new value: another past day is refused, today is not.
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after 2026-12-20"):
        update(data_dir, "o1", pickup="2026-12-06")
    with pytest.raises(object_records.InvalidRecordPayloadError):
        update(data_dir, "o1", pickup="2026-12-19")
    assert stored(data_dir)["o1"]["pickup"] == "2026-12-05"
    assert update(data_dir, "o1", pickup="2026-12-20")["pickup"] == "2026-12-20"


def test_a_past_date_cannot_be_put_onto_a_record_by_update(tmp_path, storage):
    data_dir = stage(tmp_path, {"min": "today"}, storage=storage)
    create(data_dir, "blank")
    create(data_dir, "future", pickup="2026-12-25")
    for record_id in ("blank", "future"):
        with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after"):
            update(data_dir, record_id, pickup="2000-01-01")
    assert stored(data_dir)["blank"]["pickup"] == ""
    assert stored(data_dir)["future"]["pickup"] == "2026-12-25"


def test_another_spelling_of_the_stored_instant_counts_as_a_change(tmp_path, monkeypatch):
    """Unchanged means the stored text, exactly. The same instant written
    another way is judged, which errs toward refusing."""
    data_dir = stage(tmp_path, {"min": "today"}, field_type="datetime")
    create(data_dir, "o1", pickup="2026-12-05T10:00:00Z")
    monkeypatch.setattr(object_records, "_today_utc", lambda: date(2026, 12, 20))
    update(data_dir, "o1", pickup="2026-12-05T10:00:00Z")
    with pytest.raises(object_records.InvalidRecordPayloadError):
        update(data_dir, "o1", pickup="2026-12-05T10:00:00+00:00")


def test_a_fixed_bound_is_asked_of_every_write_like_a_numeric_one(tmp_path):
    """A stored value cannot outgrow a fixed day, so there is nothing to
    forgive: a row outside it (the bound was tightened later) is refused
    until the date is corrected, as with `min` on a number."""
    data_dir = stage(tmp_path, {"min": "2026-01-01"})
    create(data_dir, "o1", cake="carrot", pickup="2026-03-01")
    stage(tmp_path, {"min": "2026-06-01"})
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after 2026-06-01"):
        update(data_dir, "o1", cake="vanilla")
    assert update(data_dir, "o1", cake="vanilla", pickup="2026-06-01")["cake"] == "vanilla"


def _trusted_create(data_dir, record_id, pickup):
    return object_records.create_collection_record(
        "orders", {"id": record_id, "pickup": pickup, "stamped": "x"},
        base_dir=data_dir, roots=[], preserve_read_only=True)


def test_a_trusted_loader_may_carry_a_past_date_but_not_past_a_fixed_bound(tmp_path):
    """`preserve_read_only` is a loader replaying another system's history:
    its dates were written on another day, so the bounds relative to today
    are not asked of it. A fixed day is not about when the write is made,
    and still binds it."""
    data_dir = stage(tmp_path, {"min": "today", "max": "today+30"})
    assert _trusted_create(data_dir, "old", "2020-01-01")["pickup"] == "2020-01-01"
    assert _trusted_create(data_dir, "far", "2030-01-01")["pickup"] == "2030-01-01"
    object_records.update_collection_record(
        "orders", "old", {"pickup": "2019-06-01", "stamped": "y"},
        base_dir=data_dir, roots=[], preserve_read_only=True)
    # The same rows from an ordinary writer are refused.
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after"):
        create(data_dir, "o1", pickup="2020-01-01")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after"):
        update(data_dir, "far", pickup="2020-01-01")

    fixed = stage(tmp_path / "fixed", {"min": "2026-01-01", "max": "today+30"})
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after 2026-01-01"):
        _trusted_create(fixed, "old", "2020-01-01")
    assert stored(fixed) == {}
    _trusted_create(fixed, "ok", "2030-01-01")                       # past the relative max only
    with pytest.raises(object_records.InvalidRecordPayloadError, match="on or after 2026-01-01"):
        object_records.update_collection_record(
            "orders", "ok", {"pickup": "2020-01-01"}, base_dir=fixed, roots=[],
            preserve_read_only=True)


def test_an_import_of_old_orders_is_not_refused_for_their_dates(tmp_path):
    """The importer's row check and its write agree: history passes a bound
    relative to today, and is still held to a fixed one."""
    data_dir = stage(tmp_path, {"min": "today"})
    row = {"id": "o1", "pickup": "2020-01-01"}
    assert object_import.validate_row(
        "orders", row, base_dir=data_dir, roots=[], known_ids={}) == []
    fixed = stage(tmp_path / "fixed", {"min": "2026-01-01"})
    assert object_import.validate_row("orders", row, base_dir=fixed, roots=[], known_ids={}) == [
        "Record field 'pickup' must be on or after 2026-01-01"]


@pytest.mark.parametrize("value", ["9999-12-31T23:00:00-05:00", "0001-01-01T00:00:00+05:00"])
def test_a_datetime_whose_utc_day_is_off_the_calendar_is_a_refusal_not_a_crash(tmp_path, value):
    """astimezone raised OverflowError, which is not a ValueError: over HTTP
    it was a 500."""
    data_dir = stage(tmp_path, {"min": "today"}, field_type="datetime")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="'pickup' is not a datetime"):
        create(data_dir, "o1", pickup=value)
    fixed = stage(tmp_path / "fixed", {"max": "2030-01-01"}, field_type="datetime")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="'pickup' is not a datetime"):
        _trusted_create(fixed, "o1", value)
    assert stored(data_dir) == {} and stored(fixed) == {}


def test_a_bound_the_write_cannot_read_refuses_the_write():
    """A field definition that never passed the load check (handed straight
    to the validator) must not pass as "no rule"."""
    for bad in ("tomorrow", 5, None, "today+1d"):
        field = {"name": "pickup", "type": "date", "validation": {"min": bad}}
        with pytest.raises(object_records.InvalidRecordPayloadError, match="validation min must be a day"):
            object_records._validate_field_rules(field, "2030-01-01")
        with pytest.raises(object_records.InvalidRecordPayloadError):
            object_records._validate_field_rules(field, "2030-01-01", value_is_new=False)


def test_a_stored_schema_with_a_bound_outside_the_grammar_takes_no_writes(tmp_path):
    data_dir = stage(tmp_path, {"min": "tomorrow"})
    with pytest.raises(ValueError):
        create(data_dir, "o1", pickup="2030-01-01")
    assert not object_records.collection_records_file("orders", base_dir=data_dir).exists()


def test_numeric_bounds_on_a_number_are_untouched(tmp_path):
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "orders.json").write_text(json.dumps({"name": "orders", "fields": [
        {"name": "id"}, {"name": "qty", "type": "integer", "validation": {"min": 1, "max": 20}}]}))
    create(data_dir, "o1", qty="20")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="is above max"):
        create(data_dir, "o2", qty="21")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="is below min"):
        update(data_dir, "o1", qty="0")


# --- set_on_create: the declaration ----------------------------------------------

STAFF_EDIT = {"edit": ["role:employee"], "default": "read"}
DEPOSIT = {"name": "deposit_cents", "type": "integer", "required": True,
           "set_on_create": True, "permissions": STAFF_EDIT}


def _deposit_schema(**changes):
    field = {**DEPOSIT, **changes}
    return {"name": "orders", "fields": [{"name": "id"}, {k: v for k, v in field.items() if v is not None}]}


def test_the_declaration_survives_normalization():
    schema = object_schemas.normalize_schema("orders", _deposit_schema())
    assert schema["fields"][1]["set_on_create"] is True
    assert object_schemas.normalize_schema("orders", schema)["fields"] == schema["fields"]
    off = object_schemas.normalize_schema("orders", _deposit_schema(set_on_create=False))
    assert "set_on_create" not in off["fields"][1]


@pytest.mark.parametrize("value", ["true", "yes", 1, 0, "false", None, [], ["role:customer"], {}],
                         ids=repr)
def test_set_on_create_that_is_not_true_or_false_is_refused_at_load(value):
    """bool("no") is True: a flag that widens who may write is never coerced."""
    schema = _deposit_schema()
    schema["fields"][1]["set_on_create"] = value
    with pytest.raises(ValueError, match=r"orders\.deposit_cents: 'set_on_create' must be true or false"):
        object_schemas.normalize_schema("orders", schema)
    with pytest.raises(ValueError, match="deposit_cents"):
        object_schemas.normalize_declaration("orders", schema)


@pytest.mark.parametrize("permissions,why", [
    (None, "no permissions: the field would not be locked after the create"),
    ("edit", "everyone edits"),
    ("hidden", "hidden from everyone: nobody could use it"),
    ({"edit": ["role:employee"]}, "no default: everyone else is unconstrained, not read"),
    ({"role:employee": "edit"}, "the same, spelt per principal"),
    ({"edit": ["role:employee"], "default": "hidden"}, "nobody is read"),
    ({"default": "edit"}, "everyone edits"),
], ids=lambda value: value if isinstance(value, str) and " " in value else None)
def test_set_on_create_without_a_read_level_to_lift_is_refused_at_load(permissions, why):
    """The key lifts `read` to `edit` for the create. Where nobody is `read`
    it does nothing, and its author believes the field is locked afterwards."""
    with pytest.raises(ValueError, match=r"orders\.deposit_cents: 'set_on_create' needs 'permissions'"):
        object_schemas.normalize_schema("orders", _deposit_schema(permissions=permissions))


def test_set_on_create_with_permissions_that_cannot_be_read_is_refused_at_load():
    with pytest.raises(ValueError, match="deposit_cents"):
        object_schemas.normalize_schema("orders", _deposit_schema(permissions={"default": "sometimes"}))
    with pytest.raises(ValueError, match="deposit_cents"):
        object_schemas.normalize_schema("orders", _deposit_schema(permissions=["role:employee"]))


@pytest.mark.parametrize("changes,message", [
    ({"read_only": True}, "computed or read-only"),
    ({"type": "computed", "formula": "1 + 1", "required": None}, "computed or read-only"),
    ({"type": "enum", "enum": ["placed", "paid"], "default": "placed",
      "transitions": {"placed": ["paid"], "paid": []}}, "transitions"),
    ({"type": "enum", "enum": ["placed", "paid"], "transitions": {}}, "transitions"),
])
def test_set_on_create_is_refused_where_it_would_contradict_another_rule(changes, message):
    with pytest.raises(ValueError, match=f"deposit_cents.*{message}"):
        object_schemas.normalize_schema("orders", _deposit_schema(**changes))


@pytest.mark.parametrize("name", ["owner_id", "user_id", "created_by", "id"])
def test_set_on_create_on_an_owner_field_is_refused_at_load(name):
    """Whose a record is belongs to the server (the stamp, `on_behalf`).
    owner_id is the field the create path stamps; user_id and created_by are
    the other names the permission engine reads an owner from."""
    schema = {"name": "orders", "fields": [
        {"name": "id"}, {"name": "title", "type": "text"}]}
    field = {"name": name, "type": "text", "set_on_create": True, "permissions": STAFF_EDIT}
    if name == "id":
        schema["fields"][0] = field
    else:
        schema["fields"].append(field)
    with pytest.raises(ValueError, match=rf"orders\.{name}: 'set_on_create' cannot sit on {name}"):
        object_schemas.normalize_schema("orders", schema)
    assert set(object_permissions.OWNER_KEYS) == {"owner_id", "user_id", "created_by"}


@pytest.mark.parametrize("rule", [
    {"when": {"status": ["approved"]}, "except": []},
    {"when": {"status": "approved"}, "fields": ["title"]},
    {"when": {"kind": "x", "status": ["approved", "paid"]}, "except": ["title"], "allow_delete": True},
])
def test_set_on_create_on_a_field_that_locks_the_record_is_refused_at_load(rule):
    """A customer could create an order already "approved"; the rule would
    then freeze it, and staff could not correct it."""
    schema = {"name": "orders", "fields": [
        {"name": "id"}, {"name": "title", "type": "text"}, {"name": "kind", "type": "text"},
        {"name": "status", "type": "enum", "enum": ["placed", "approved", "paid"],
         "default": "placed", "set_on_create": True, "permissions": STAFF_EDIT},
    ], "locked_when": [{"when": {"kind": "never"}, "except": []}, rule]}
    with pytest.raises(ValueError, match=r"orders\.status: 'set_on_create'.*locked_when rule 2 "
                                         r"reads \(when\.status\)"):
        object_schemas.normalize_schema("orders", schema)
    # A rule that only FREEZES the field (does not read it) is the point of the pair.
    schema["locked_when"] = [{"when": {"kind": "closed"}, "fields": ["status"]}]
    assert object_schemas.normalize_schema("orders", schema)["fields"][3]["set_on_create"] is True


# --- set_on_create: the resolver ----------------------------------------------------


def _resolver_box(tmp_path, field):
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "orders.json").write_text(json.dumps(
        {"name": "orders", "fields": [{"name": "id"}, field, {"name": "cake", "type": "text"}]}))
    return data_dir


def _denied(data_dir, role=None, **keywords):
    subject = object_permissions.PermissionSubject(
        user_id="u1", roles=frozenset({role} if role else set()))
    return object_field_permissions.denied_write_fields(
        "orders", ["deposit_cents", "cake"], subject=subject,
        policy=object_permissions.PermissionPolicy(), record={}, base_dir=data_dir, roots=[],
        **keywords)


def test_the_resolver_lifts_read_only_for_a_create_and_only_when_told(tmp_path):
    data_dir = _resolver_box(tmp_path, DEPOSIT)
    assert _denied(data_dir, creating=True) == []
    assert _denied(data_dir, creating=False) == ["deposit_cents"]
    assert _denied(data_dir) == ["deposit_cents"]                    # a caller that does not say: update
    assert _denied(data_dir, creating=1) == ["deposit_cents"]        # truthy is not True
    assert _denied(data_dir, role="employee") == []                  # staff, as before


def test_the_resolver_never_lifts_hidden(tmp_path):
    field = {**DEPOSIT, "permissions": {"edit": ["role:employee"], "read": ["role:customer"],
                                        "default": "hidden"}}
    data_dir = _resolver_box(tmp_path, field)
    assert _denied(data_dir, creating=True) == ["deposit_cents"]                    # hidden from them
    assert _denied(data_dir, role="customer", creating=True) == []
    assert _denied(data_dir, role="customer") == ["deposit_cents"]


def test_the_resolver_reads_only_an_exact_true_from_a_schema_it_did_not_normalize(tmp_path, monkeypatch):
    """Whatever hands the resolver a field (a derived schema, a cache), a
    flag that is not the boolean true lifts nothing."""
    for flag in ("true", 1, "yes", ["x"], None, False):
        field = {**DEPOSIT, "set_on_create": flag}
        monkeypatch.setattr(object_field_permissions, "_schema_field_map",
                            lambda *a, _f=field, **k: {"deposit_cents": _f})
        assert _denied(tmp_path, creating=True) == ["deposit_cents"], flag
    monkeypatch.setattr(object_field_permissions, "_schema_field_map",
                        lambda *a, **k: {"deposit_cents": dict(DEPOSIT)})
    assert _denied(tmp_path, creating=True) == []


def test_a_field_without_the_flag_is_judged_on_create_as_before(tmp_path):
    field = {k: v for k, v in DEPOSIT.items() if k != "set_on_create"}
    data_dir = _resolver_box(tmp_path, field)
    assert _denied(data_dir, creating=True) == ["deposit_cents"]


# --- the bakery, over HTTP ----------------------------------------------------------

ORDERS = "/collections/cake_orders/records"


def bakery(tmp_path, *, deposit=DEPOSIT, pickup_validation=None, extra_fields=()):
    root = tmp_path / "packages"
    for name in ("app-nav", "app-views"):
        shutil.copytree(ROOT / "packages" / name, root / name)
    package = new_package.create_package("app-cakes", packages_dir=root, collection="cake_orders")
    schema_path = package / "schemas" / "cake_orders.json"
    schema = json.loads(schema_path.read_text())
    schema["fields"].append(deposit)
    schema["fields"].append({"name": "pickup_date", "type": "date",
                             "validation": pickup_validation or {"min": "today"}})
    schema["fields"].extend(extra_fields)
    schema_path.write_text(json.dumps(schema))
    rules_path = package / "permissions" / "rules.json"
    rules = json.loads(rules_path.read_text())
    rules["rules"].append({"effect": "allow", "principal": "role:employee",
                           "actions": ["read", "update"], "collection": "cake_orders",
                           "reason": "staff work every order"})
    rules_path.write_text(json.dumps(rules))
    return root


def order(**fields):
    return {"title": "Birthday cake", "deposit_cents": "2500", "pickup_date": "2026-12-24", **fields}


def _box(tmp_path, **keywords):
    box = Sandbox(["app-cakes"], packages_dir=bakery(tmp_path, **keywords))
    return box


def test_a_customer_sets_the_deposit_when_ordering_and_only_staff_change_it_after(tmp_path):
    with _box(tmp_path) as box:
        box.add_user("cust")
        box.add_user("emp", roles=["employee"])

        status, body = box.call("cust", "POST", ORDERS, order())
        assert status == 201, body
        assert body["record"]["deposit_cents"] == "2500"
        path = f"{ORDERS}/{body['record']['id']}"

        # After the create the field is read for the customer: changed,
        # blank or sent back as it is. PUT is the record API's one update
        # (PATCH is not a route; if it becomes one it must answer the same).
        for value in ("1", "", "2500"):
            status, answer = box.call("cust", "PUT", path, {"deposit_cents": value})
            assert (status, answer.get("denied_fields")) == (403, ["deposit_cents"]), value
        assert box.call("cust", "PUT", path, {"title": "x", "deposit_cents": "1"})[0] == 403
        assert box.call("cust", "PATCH", path, {"deposit_cents": "1"})[0] == 405
        assert box.call("cust", "PUT", path, {"title": "Wedding cake"})[0] == 200    # their other fields
        assert box.call("cust", "GET", path)[1]["record"]["deposit_cents"] == "2500"

        status, answer = box.call("emp", "PUT", path, {"deposit_cents": "3000"})
        assert status == 200, answer
        assert box.call("cust", "GET", path)[1]["record"]["deposit_cents"] == "3000"


def test_a_required_set_on_create_field_no_longer_deadlocks(tmp_path):
    with _box(tmp_path) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order(deposit_cents=""))
        assert status == 400 and "deposit_cents" in body["error"]                    # required
        fields = order()
        del fields["deposit_cents"]
        assert box.call("cust", "POST", ORDERS, fields)[0] == 400
        assert box.call("cust", "POST", ORDERS, order())[0] == 201                   # and may be sent


def test_without_the_flag_the_same_field_is_still_refused_on_create(tmp_path):
    """The rule the flag relaxes, unrelaxed: nothing changed for a schema
    that does not declare it."""
    plain = {k: v for k, v in DEPOSIT.items() if k not in ("set_on_create", "required")}
    with _box(tmp_path, deposit=plain) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order())
        assert (status, body["denied_fields"]) == (403, ["deposit_cents"])


def test_a_second_create_on_the_same_id_does_not_rewrite_the_field(tmp_path):
    """The create allowance is not an update by another name: an id that
    exists is a 409 and the stored value stands."""
    with _box(tmp_path) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order(id="order-1"))
        assert status == 201, body
        status, body = box.call("cust", "POST", ORDERS, order(id="order-1", deposit_cents="1"))
        assert status == 409, body
        assert box.call("cust", "GET", f"{ORDERS}/order-1")[1]["record"]["deposit_cents"] == "2500"


def test_a_field_hidden_from_the_creator_is_not_settable_on_create(tmp_path):
    hidden = {"name": "margin_cents", "type": "integer", "set_on_create": True,
              "permissions": {"edit": ["role:employee"], "read": ["role:auditor"], "default": "hidden"}}
    with _box(tmp_path, extra_fields=[hidden]) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order(margin_cents="5"))
        assert (status, body["denied_fields"]) == (403, ["margin_cents"])


def test_other_restricted_fields_in_the_same_create_are_still_refused(tmp_path):
    internal = {"name": "internal_note", "type": "text", "permissions": STAFF_EDIT}
    with _box(tmp_path, extra_fields=[internal]) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order(internal_note="vip"))
        assert (status, body["denied_fields"]) == (403, ["internal_note"])


def test_set_on_create_does_not_let_someone_create_who_may_not(tmp_path):
    """It refines the create the policy already allowed; it grants nothing."""
    with _box(tmp_path) as box:
        box.add_user("cust")
        box.add_user("emp", roles=["employee"])
        assert box.call("anon", "POST", ORDERS, order())[0] in (401, 403)
        # A customer cannot create an order owned by someone else to set its deposit.
        status, body = box.call("cust", "POST", ORDERS, order(owner_id="emp"))
        assert status == 403, body


def test_a_customer_cannot_order_for_a_past_date_or_move_an_order_into_the_past(tmp_path):
    with _box(tmp_path) as box:
        box.add_user("cust")
        status, body = box.call("cust", "POST", ORDERS, order(pickup_date="2001-02-28"))
        assert status == 400
        assert body["error"] == "Record field 'pickup_date' must be on or after 2026-12-05 (today, UTC)"
        status, body = box.call("cust", "POST", ORDERS, order())
        assert status == 201, body
        path = f"{ORDERS}/{body['record']['id']}"
        status, body = box.call("cust", "PUT", path, {"pickup_date": "2000-01-01"})
        assert status == 400 and "on or after" in body["error"], body
        assert box.call("cust", "PATCH", path, {"pickup_date": "2000-01-01"})[0] == 405
        assert box.call("cust", "GET", path)[1]["record"]["pickup_date"] == "2026-12-24"
        assert box.call("cust", "PUT", path, {"pickup_date": "2026-12-26"})[0] == 200


def test_a_package_with_a_bad_declaration_is_not_installed(tmp_path):
    for deposit, pickup in [
        ({**DEPOSIT, "permissions": {"edit": ["role:employee"]}}, None),
        (DEPOSIT, {"min": "tomorrow"}),
    ]:
        target = tmp_path / ("a" if pickup is None else "b")
        with pytest.raises(Exception, match="deposit_cents|pickup_date"):
            with Sandbox(["app-cakes"],
                         packages_dir=bakery(target, deposit=deposit, pickup_validation=pickup)):
                pass


# --- the documented example ----------------------------------------------------


@pytest.mark.parametrize("page,heading", [
    ("validation-and-logic.md", "### Upper bounds, dates, and fields set once"),
    ("zero-to-code.md", "What \"bounds\" covers is wider than it looks."),
])
def test_the_example_the_docs_print_loads_and_does_what_the_page_says(tmp_path, page, heading):
    text = (ROOT / "docs" / page).read_text(encoding="utf-8")
    block = text.split(heading, 1)[1].split("```json\n", 1)[1].split("```", 1)[0]
    fields = json.loads(f"[{block}]")
    assert [field["name"] for field in fields] == [
        "customer_name", "quantity", "pickup_date", "deposit_cents"]
    schema = object_schemas.normalize_declaration(
        "cake_orders", {"name": "cake_orders", "fields": [{"name": "id"}, *fields]})
    data_dir = tmp_path / "data"
    (data_dir / "schemas").mkdir(parents=True)
    (data_dir / "schemas" / "cake_orders.json").write_text(json.dumps(schema))

    def make(record_id, **changes):
        record = {"id": record_id, "customer_name": "Ann", "quantity": "1",
                  "pickup_date": "2026-12-24", "deposit_cents": "2500", **changes}
        return object_records.create_collection_record(
            "cake_orders", record, base_dir=data_dir, roots=[])

    make("ok")
    for changes in ({"customer_name": "x" * 40000}, {"quantity": "51"},
                    {"deposit_cents": "99999999999999999999999999"},
                    {"pickup_date": "2001-02-28"}, {"pickup_date": "2027-03-06"}):
        with pytest.raises(object_records.InvalidRecordPayloadError):
            make("bad", **changes)
    make("edge", pickup_date="2027-03-05")                           # today+90
