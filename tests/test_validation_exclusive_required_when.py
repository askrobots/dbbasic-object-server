"""Strict bounds and conditional required fields, declared on the field.

`validation.exclusive_min` / `exclusive_max` (strictly greater / less) and
`validation.required_when` (non-blank while the stored-after-write record
matches `{field: value | [values]}`) are checked by object_records next to
`min` / `max` / `required`, so every writer meets them, HTTP and storage
level, on create and on update. Three shipped hooks used to say the same
things in code ("quantity must be positive", "a matched line names its
target"); the claim worth pinning is that the declaration refuses what the
hook refused, for the writers the hook never reached.
"""

import json
from pathlib import Path

import pytest

import object_records
import object_schemas
import object_server
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request

AUTH = [("authorization", f"Token {TEST_ADMIN_TOKEN}")]

FIELDS = [
    {"name": "id"},
    {"name": "quantity", "type": "number", "validation": {"exclusive_min": 0}},
    {"name": "count", "type": "integer",
     "validation": {"exclusive_min": 0, "exclusive_max": 10}},
    {"name": "match_status", "type": "enum", "default": "open",
     "enum": ["open", "matched", "resolved"]},
    {"name": "target", "type": "text",
     "validation": {"required_when": {"match_status": "matched"}}},
    {"name": "flagged", "type": "boolean", "default": "false"},
    {"name": "note", "type": "text",
     "validation": {"required_when": {"match_status": ["matched", "resolved"],
                                       "flagged": "true"}}},
]


def stage(tmp_path, fields=FIELDS, storage=None):
    data_dir = tmp_path / "data"
    schema = {"name": "things", "version": 1, "fields": fields}
    if storage:
        schema["storage"] = storage
    (data_dir / "schemas").mkdir(parents=True, exist_ok=True)
    (data_dir / "schemas" / "things.json").write_text(json.dumps(schema))
    return data_dir


def create(data_dir, record_id, **fields):
    return object_records.create_collection_record(
        "things", {"id": record_id, **fields}, base_dir=data_dir, roots=[])


def update(data_dir, record_id, **changes):
    return object_records.update_collection_record(
        "things", record_id, changes, base_dir=data_dir, roots=[])


def stored(data_dir):
    return {row["id"]: row for row in
            object_records.read_collection_records("things", base_dir=data_dir, roots=[])}


@pytest.fixture(params=["classic", "append"])
def storage(request):
    return request.param


# --- the declarations -----------------------------------------------------------


def test_the_declarations_survive_normalization_and_required_when_values_become_lists():
    schema = object_schemas.normalize_schema("things", {"name": "things", "fields": FIELDS})
    by_name = {field["name"]: field for field in schema["fields"]}
    assert by_name["quantity"]["validation"] == {"exclusive_min": 0}
    assert by_name["target"]["validation"] == {"required_when": {"match_status": ["matched"]}}
    again = object_schemas.normalize_schema("things", schema)
    assert again["fields"] == schema["fields"]


def _with(validation, **field):
    return [{"name": "id"},
            {"name": "match_status", "type": "text"},
            {"name": "quantity", "type": "number", "validation": validation, **field}]


@pytest.mark.parametrize("validation", [
    {"exclusive_min": "lots"},
    {"exclusive_min": True},                        # a bool is not a bound
    {"exclusive_max": None},
    {"exclusive_min": [0]},
    {"exclusive_min": "nan"},
    {"exclusive_max": "inf"},
    {"exclusive_min": 5, "exclusive_max": 5},       # no value is allowed
    {"exclusive_min": 5, "exclusive_max": 3},
    {"exclusive_min": 5, "max": 5},                 # strictly above 5 and at most 5
    {"min": 5, "exclusive_max": 5},
    {"required_when": ["match_status"]},            # not the field: value shape
    {"required_when": {}},                          # always true is not a state
    {"required_when": "matched"},
    {"required_when": {"match_status": []}},
    {"required_when": {"match_status": [3]}},
    {"required_when": {"match_status": {"is": "x"}}},
    {"required_when": {"quantity": "1"}},           # depends on itself
    {"required_when": {"no such field": "x"}},
    {"required_when": {"ghost_field": "x"}},        # a typo would never apply
], ids=lambda value: json.dumps(value))
def test_a_malformed_declaration_is_refused_not_ignored(validation):
    with pytest.raises(ValueError):
        object_schemas.normalize_schema(
            "things", {"name": "things", "fields": _with(validation)})


def test_an_exclusive_bound_on_a_text_field_is_refused():
    fields = [{"name": "id"}, {"name": "label", "type": "text",
                               "validation": {"exclusive_min": 0}}]
    with pytest.raises(ValueError, match="numeric"):
        object_schemas.normalize_schema("things", {"name": "things", "fields": fields})


def test_required_when_on_a_computed_field_is_refused():
    fields = [{"name": "id"}, {"name": "status", "type": "text"},
              {"name": "total", "type": "computed", "formula": "1 + 1",
               "validation": {"required_when": {"status": "x"}}}]
    with pytest.raises(ValueError, match="computed or read-only"):
        object_schemas.normalize_schema("things", {"name": "things", "fields": fields})


# --- exclusive bounds -----------------------------------------------------------


@pytest.mark.parametrize("value", ["0", "0.0", "-1", "-0.0000001"])
def test_a_value_at_or_below_an_exclusive_min_is_refused_and_nothing_is_written(
        tmp_path, storage, value):
    data_dir = stage(tmp_path, storage=storage)
    with pytest.raises(object_records.InvalidRecordPayloadError,
                       match="'quantity' must be greater than 0"):
        create(data_dir, "t1", quantity=value)
    assert stored(data_dir) == {}


@pytest.mark.parametrize("value", ["0.0000001", "1", "1e-9", "0.5"])
def test_a_value_just_above_an_exclusive_min_is_accepted(tmp_path, value):
    data_dir = stage(tmp_path)
    assert create(data_dir, "t1", quantity=value)["quantity"] == value


def test_exclusive_max_refuses_the_bound_itself(tmp_path, storage):
    data_dir = stage(tmp_path, storage=storage)
    assert create(data_dir, "t1", count="9")["count"] == "9"
    for value in ("10", "11"):
        with pytest.raises(object_records.InvalidRecordPayloadError,
                           match="'count' must be less than 10"):
            create(data_dir, "t2", count=value)


def test_an_update_to_the_bound_is_refused_and_a_blank_value_is_not_a_value(tmp_path):
    data_dir = stage(tmp_path)
    create(data_dir, "t1", quantity="2")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="greater than 0"):
        update(data_dir, "t1", quantity="0")
    assert stored(data_dir)["t1"]["quantity"] == "2"
    # Like min and max: an absent value is for `required` to refuse, not a bound.
    assert create(data_dir, "t2")["id"] == "t2"
    assert update(data_dir, "t1", match_status="resolved")["quantity"] == "2"


def test_a_non_number_is_still_the_type_error(tmp_path):
    data_dir = stage(tmp_path)
    with pytest.raises(object_records.InvalidRecordPayloadError, match="must be a number"):
        create(data_dir, "t1", quantity="lots")


# --- required_when --------------------------------------------------------------


def test_a_blank_field_is_refused_while_the_condition_holds(tmp_path, storage):
    data_dir = stage(tmp_path, storage=storage)
    for blank in ({}, {"target": ""}, {"target": "   "}):
        with pytest.raises(object_records.InvalidRecordPayloadError,
                           match="'target' is required when match_status is matched"):
            create(data_dir, "t1", match_status="matched", **blank)
    assert stored(data_dir) == {}
    assert create(data_dir, "t1", match_status="matched", target="payments/p1")["target"]
    assert create(data_dir, "t2", match_status="open")["id"] == "t2"


def test_an_update_is_judged_on_the_record_as_it_will_be_stored(tmp_path, storage):
    data_dir = stage(tmp_path, storage=storage)
    create(data_dir, "t1")
    with pytest.raises(object_records.InvalidRecordPayloadError, match="'target' is required"):
        update(data_dir, "t1", match_status="matched")
    assert stored(data_dir)["t1"]["match_status"] == "open"
    # The write that sets the condition may also set the field ...
    assert update(data_dir, "t1", match_status="matched", target="payments/p1")["target"]
    # ... a write that leaves the field alone is judged by what is stored ...
    assert update(data_dir, "t1", match_status="matched")["target"] == "payments/p1"
    # ... one that blanks it while the condition holds is refused ...
    with pytest.raises(object_records.InvalidRecordPayloadError, match="'target' is required"):
        update(data_dir, "t1", target="")
    # ... and moving out of the state frees the field.
    assert update(data_dir, "t1", match_status="open", target="")["target"] == ""


def test_every_condition_must_hold_and_each_may_list_values(tmp_path):
    data_dir = stage(tmp_path)
    assert create(data_dir, "t1", match_status="matched", target="a/b")["id"] == "t1"
    assert create(data_dir, "t2", flagged="true", match_status="open")["id"] == "t2"
    for status in ("matched", "resolved"):
        with pytest.raises(object_records.InvalidRecordPayloadError,
                           match="'note' is required when match_status is one of "
                                 "matched, resolved and flagged is true"):
            create(data_dir, "t3", match_status=status, target="a/b", flagged="true")


def test_a_boolean_condition_matches_however_it_was_spelled(tmp_path):
    data_dir = stage(tmp_path)
    for spelling in ("True", "1", "yes"):
        with pytest.raises(object_records.InvalidRecordPayloadError, match="'note' is required"):
            create(data_dir, "t1", match_status="resolved", flagged=spelling)


# --- over HTTP ------------------------------------------------------------------


def http_site(tmp_path, monkeypatch):
    data_dir = stage(tmp_path)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    enable_admin_token(monkeypatch)
    return data_dir


def post(record):
    return request("/collections/things/records", method="POST",
                   body=json.dumps(record).encode("utf-8"), headers=AUTH)


def put(record_id, changes):
    return request(f"/collections/things/records/{record_id}", method="PUT",
                   body=json.dumps(changes).encode("utf-8"), headers=AUTH)


def test_a_refusal_over_http_is_the_ordinary_400(tmp_path, monkeypatch):
    data_dir = http_site(tmp_path, monkeypatch)

    status, _, payload = post({"id": "t1", "quantity": "0"})
    assert status == 400
    assert payload["status"] == "error"
    assert "'quantity' must be greater than 0" in payload["error"]

    status, _, payload = post({"id": "t1", "match_status": "matched"})
    assert status == 400
    assert "'target' is required when match_status is matched" in payload["error"]
    assert stored(data_dir) == {}

    assert post({"id": "t1", "quantity": "2"})[0] == 201
    status, _, payload = put("t1", {"match_status": "matched"})
    assert status == 400
    assert "'target' is required" in payload["error"]
    assert put("t1", {"match_status": "matched", "target": "payments/p1"})[0] == 200
