"""DRON write semantics: what the engine does with one create, update or delete.

docs/dron-write-semantics.md states, statement by numbered statement (S1, S2,
...), the order of every check that can refuse a write, what a refusal
leaves behind, what blank and null mean, when derived values are computed,
what a partial update means and which clock a comparison reads. It is written
for someone building a second engine, so it says what THIS engine does today,
including the parts listed under "Open questions" that may change.

Each test below names the statements it pins in its docstring ("Pins S12,
S40."). Statements an older test already pins are listed, with that test's
name, in the table at the end of the document;
test_every_statement_in_the_document_is_pinned holds the two together, so a
statement added to the page without a test, or a cited test that is renamed,
fails here.

Everything runs against the real server (scripts/try_package.Sandbox: the ASGI
app in this process, permission enforcement on) with a toy package written
into tmp_path, so what is pinned is the engine, not any shipped app:

    tags     (id, name)                                   a plain relation target
    parents  (id, label, owner_id, total = sum of specs.qty)
             locked check parent_gate: no update while label is frozen-total
    specs    every declaration the write path reads: required, defaults,
             bounds, required_when, a guarded state machine, relations (one
             with requires), a field permission, formulas (one with its own
             bound), unique, locked_when, a locked check and a pre-write hook

The hook and the checks decide from the record's title ("hook-refuse",
"check-refuse", ...), so one request can break two rules at once and the test
can say which refusal wins. Behaviour the page lists under "Open questions"
is pinned as it is today when that is safe to pin. Where today's outcome is
unsafe, the test asserts the safe outcome and is a strict xfail: the gap is
on record, and a fix turns it into a pass that fails the run until this file
and the page change with it.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

import object_attention
import object_permissions
import object_records
import object_schemas
import object_server
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "dron-write-semantics.md"
SPECS = "/collections/specs/records"
PARENTS = "/collections/parents/records"
TAGS = "/collections/tags/records"

HOOK = '''\
import os

import object_records


def _base():
    return os.environ["DBBASIC_DATA_DIR"]


def BEFORE_WRITE(request):
    record = request["record"] or {}
    title = str(record.get("title") or "")
    action = request["action"]
    # A writer that lands between this request's permission check and its
    # write lock: a storage-level update, made from here so the interleaving
    # is exact rather than a race the test has to win.
    if action == "update" and "race-approve" in title:
        object_records.update_collection_record(
            "specs", record["id"], {"status": "approved", "note": "n"},
            base_dir=_base(), actor="racer")
    if action == "update" and "race-give" in title:
        object_records.update_collection_record(
            "specs", record["id"], {"owner_id": "bob"}, base_dir=_base(), actor="racer")
    if action == "delete" and "race-give" in title:
        object_records.update_collection_record(
            "specs", record["id"], {"owner_id": "bob"}, base_dir=_base(), actor="racer")
    if action == "delete" and "hook-keep" in title:
        return {"error": "the hook keeps this row", "status": 422}
    if action != "delete" and "hook-refuse" in title:
        return {"error": "the hook refuses", "status": 422}
    if action == "create" and "hook-forty" in title:
        return {"record": {**record, "qty": "40"}}
    return None


def LOCKED_CHECK(request):
    record = request["record"] or {}
    title = str(record.get("title") or "")
    if request["action"] == "delete":
        return {"error": "the check keeps this row"} if "check-keep" in title else None
    if "check-refuse" in title:
        return {"error": "the check refuses"}
    return None


def PARENT_CHECK(request):
    existing = request["existing"] or {}
    if request["action"] == "update" and existing.get("label") == "frozen-total":
        return {"error": "this parent's totals are frozen"}
    return None
'''

SPEC_FIELDS = [
    {"name": "id"},
    {"name": "title", "type": "text", "required": True},
    {"name": "code", "type": "text"},
    {"name": "status", "type": "enum", "enum": ["draft", "approved", "archived"], "default": "draft",
     "transitions": {
         "draft": ["approved", {"to": "archived", "when": {"owner_id": "$user_id"}}],
         "approved": ["archived", {"to": "draft", "when": {"lvl": "high"}}],
         "archived": [],
     }},
    {"name": "qty", "type": "integer", "validation": {"min": 0, "max": 100}},
    {"name": "price", "type": "number", "validation": {"exclusive_min": 0}},
    {"name": "note", "type": "text", "validation": {"required_when": {"status": "approved"}}},
    {"name": "parent_id", "type": "text", "relation": {"collection": "parents", "requires": "update"}},
    {"name": "tag_id", "type": "text", "relation": {"collection": "tags"}},
    {"name": "owner_id", "type": "text"},
    {"name": "secret", "type": "text", "permissions": {"default": "read"}},
    {"name": "lvl", "type": "text", "default": "low"},
    {"name": "day", "type": "date"},
    {"name": "when_at", "type": "datetime"},
    {"name": "flag", "type": "boolean"},
    {"name": "created_at", "type": "datetime", "read_only": True},
    {"name": "double_qty", "type": "computed", "formula": "qty * 2"},
    {"name": "headroom", "type": "computed", "formula": "100 - qty", "validation": {"min": 10}},
]

OWN_SPECS = {"effect": "allow", "principal": "registered", "actions": ["create", "read", "update", "delete"],
             "collection": "specs", "row_filter": {"owner_id": "$user_id"}, "reason": "own rows"}
OWN_PARENTS = {"effect": "allow", "principal": "registered", "actions": ["create", "read", "update"],
               "collection": "parents", "row_filter": {"owner_id": "$user_id"}, "reason": "own parents"}
ALL_TAGS = {"effect": "allow", "principal": "registered", "actions": ["create", "read"],
            "collection": "tags", "reason": "shared tags"}


def write_package(root: Path, *, rules=()) -> Path:
    package = root / "app-specs"
    for folder in ("schemas", "permissions", "objects/hook"):
        (package / folder).mkdir(parents=True, exist_ok=True)
    (package / "objects" / "hook" / "specs.py").write_text(HOOK)
    schemas = {
        "tags": {"name": "tags", "version": 1, "fields": [{"name": "id"}, {"name": "name", "type": "text"}]},
        "parents": {"name": "parents", "version": 1, "fields": [
            {"name": "id"}, {"name": "label", "type": "text"}, {"name": "owner_id", "type": "text"},
            {"name": "total", "type": "computed",
             "rollup": {"collection": "specs", "fk_field": "parent_id", "op": "sum", "field": "qty"}},
        ], "locked_checks": [{"name": "parent_gate", "object": "hook_specs", "function": "PARENT_CHECK",
                              "lock": "parents"}]},
        "specs": {"name": "specs", "version": 1, "fields": SPEC_FIELDS,
                  "unique": [{"fields": ["code"], "ignore_case": True}],
                  "locked_when": [{"when": {"status": "approved"}, "except": ["status", "note"]}],
                  "locked_checks": [{"name": "gate", "object": "hook_specs", "reads": ["parents"],
                                     "lock": "specs"}],
                  "hooks": {"before_write": "hook_specs"}},
    }
    for name, schema in schemas.items():
        (package / "schemas" / f"{name}.json").write_text(json.dumps(schema))
    (package / "permissions" / "rules.json").write_text(json.dumps(
        {"rules": [OWN_SPECS, OWN_PARENTS, ALL_TAGS, *rules]}))
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "app-specs", "name": "Specs", "version": "0.1.0",
        "objects": [{"id": "hook_specs", "path": "objects/hook/specs.py"}],
        "schemas": [{"collection": name, "path": f"schemas/{name}.json"} for name in schemas],
        "permissions": [{"path": "permissions/rules.json"}],
    }))
    return root


def sandbox(tmp_path, *, rules=(), enforce=True) -> Sandbox:
    return Sandbox(["app-specs"], packages_dir=write_package(tmp_path / "packages", rules=rules),
                   enforce=enforce)


def people(box, *names):
    for name in names:
        box.add_user(name)


def stored(box, collection, record_id):
    return object_records.get_collection_record(collection, record_id, base_dir=box.data_dir)


def refusal(answer):
    """(status, code or None) of a refused call."""
    status, body = answer
    return status, (body.get("code") if isinstance(body, dict) else None)


# --- 1. values: missing, null, blank -------------------------------------------


def test_null_is_blank_and_numbers_and_booleans_are_stored_as_their_text(tmp_path):
    """Pins S1."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        status, body = box.call("ann", "POST", SPECS, {"id": "a", "title": True, "qty": None, "flag": False})
        assert status == 201
        assert (body["record"]["title"], body["record"]["qty"], body["record"]["flag"]) == ("True", "", "false")
        # 1.0 is the text "1.0", which is not an integer.
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "qty": 1.0})[1]["error"] == \
            "Record field 'qty' must be an integer"
        status, body = box.call("ann", "POST", SPECS, {"id": "c", "title": {"a": 1}})
        assert (status, body["error"]) == (400, "Record field value must be scalar or null: title")
        for sent in ({}, {"id": None}, {"id": ""}):
            status, body = box.call("ann", "POST", SPECS, {"title": "t", **sent})
            assert status == 201 and re.fullmatch(r"[0-9a-f-]{36}", body["record"]["id"]), body


def test_defaults_fill_a_missing_null_or_empty_value_on_create_and_never_on_update(tmp_path):
    """Pins S2."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        for record_id, sent in (("a", {}), ("b", {"lvl": None}), ("c", {"lvl": ""})):
            status, body = box.call("ann", "POST", SPECS, {"id": record_id, "title": "t", **sent})
            assert (status, body["record"]["lvl"]) == (201, "low")
        assert box.call("ann", "POST", SPECS, {"id": "d", "title": "t", "lvl": " "})[1]["record"]["lvl"] == " "
        status, body = box.call("ann", "PUT", f"{SPECS}/c", {"lvl": None})
        assert (status, body["record"]["lvl"]) == (200, "")
        assert box.call("ann", "PUT", f"{SPECS}/c", {"title": "u"})[1]["record"]["lvl"] == ""


def test_required_refuses_missing_null_and_empty_and_accepts_spaces(tmp_path):
    """Pins S3 (required)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        for sent in ({}, {"title": None}, {"title": ""}):
            assert box.call("ann", "POST", SPECS, {"id": "a", **sent}) == \
                (400, {"status": "error", "error": "Record field 'title' is required"})
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "   "})[0] == 201
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": None})[0] == 400


def test_required_when_treats_spaces_as_blank(tmp_path):
    """Pins S3 (required_when)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        for note in (None, "", "   "):
            status, body = box.call("ann", "PUT", f"{SPECS}/a", {"status": "approved", "note": note})
            assert (status, body["error"]) == (400, "Record field 'note' is required when status is approved")
        assert box.call("ann", "PUT", f"{SPECS}/a", {"status": "approved", "note": "n"})[0] == 200


def test_bounds_leave_a_blank_value_to_required_and_spaces_are_a_type_error(tmp_path):
    """Pins S3 (bounds)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "", "price": ""})[0] == 201
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "price": " "})[1]["error"] == \
            "Record field 'price' must be a number"
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "qty": " "})[1]["error"] == \
            "Record field 'qty' must be an integer"
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "price": "0"})[1]["error"] == \
            "Record field 'price' must be greater than 0"


def test_a_relation_of_spaces_is_not_an_id_and_an_empty_one_is_no_pointer(tmp_path):
    """Pins S3 (relation)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "tag_id": ""})[0] == 201
        for pointer in ("tag_id", "parent_id"):
            status, body = box.call("ann", "POST", SPECS, {"id": "b", "title": "t", pointer: "  "})
            assert (status, body["error"]) == (400, f"Record field '{pointer}' relation value is not a valid record id")


def _with_schema(box, edit, change):
    """Make a storage write under an edited specs schema, then put the schema
    back: the way a row written before a declaration existed looks."""
    schema = json.loads(json.dumps(object_schemas.get_schema("specs", base_dir=box.data_dir)))
    edited = json.loads(json.dumps(schema))
    edit(edited)
    object_schemas.replace_schema("specs", edited, base_dir=box.data_dir)
    try:
        change()
    finally:
        object_schemas.replace_schema("specs", schema, base_dir=box.data_dir)


def _without_transitions(box, change):
    def plain(schema):
        for field in schema["fields"]:
            field.pop("transitions", None)
    _with_schema(box, plain, change)


def test_a_unique_key_of_spaces_is_no_key(tmp_path):
    """Pins S3 (unique)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        for record_id in ("a", "b"):
            assert box.call("ann", "POST", SPECS, {"id": record_id, "title": "t", "code": "   "})[0] == 201


def test_a_blank_state_may_move_to_any_state_but_no_state_may_move_to_blank(tmp_path):
    """Pins S3 (transitions)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        assert box.call("ann", "PUT", f"{SPECS}/a", {"status": ""})[1]["error"] == \
            "Record field 'status' cannot move from 'draft' to '' (allowed: approved, archived)"
        _without_transitions(box, lambda: object_records.update_collection_record(
            "specs", "a", {"status": ""}, base_dir=box.data_dir))
        assert stored(box, "specs", "a")["status"] == ""
        # archived lists no moves out; the move into it is judged from blank.
        assert box.call("ann", "PUT", f"{SPECS}/a", {"status": "archived"})[0] == 200
        assert box.call("ann", "PUT", f"{SPECS}/a", {"status": "draft"})[1]["error"] == \
            "Record field 'status' cannot move from 'archived' to 'draft' (allowed: none)"


def test_values_are_stored_as_sent_except_booleans(tmp_path):
    """Pins S4."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        status, body = box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "price": " 5 ", "qty": "+15",
                                                         "flag": "Yes"})
        assert status == 201
        assert (body["record"]["price"], body["record"]["qty"], body["record"]["flag"]) == (" 5 ", "+15", "true")
        assert body["record"]["double_qty"] == "30"


def test_a_key_the_schema_does_not_declare_is_stored_unchecked(tmp_path):
    """Pins S5."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "colour": "red"})[0] == 201
        assert stored(box, "specs", "a")["colour"] == "red"


def test_date_and_datetime_accept_what_the_host_python_parses(tmp_path):
    """Pins S6. The compact date is the open question: the engine accepts the
    compact form because fromisoformat does."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        accepted = [("day", "2026-01-01"), ("when_at", "2026-01-01"), ("when_at", "2026-01-01T10:00:00"),
                    ("when_at", "2026-01-01T10:00:00Z"), ("when_at", "2026-01-01T10:00:00+05:00"),
                    ("when_at", "2026-01-01 10:00")]
        for number, (field, value) in enumerate(accepted):
            status, body = box.call("ann", "POST", SPECS, {"id": f"a{number}", "title": "t", field: value})
            assert (status, body["record"][field]) == (201, value), (field, value)
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "day": "2026-01-01T10:00:00"})[1]["error"] \
            == "Record field 'day' must be a date"
        compact = box.call("ann", "POST", SPECS, {"id": "c", "title": "t", "day": "20260101"})[0]
        assert compact == 201


# --- 2-4. the order of a create, an update and a delete ---------------------------


def test_a_malformed_create_body_is_refused_before_anyone_is_asked(tmp_path):
    """Pins S10."""
    with sandbox(tmp_path) as box:
        for body, error in (([1], "JSON body must be an object"), ({}, "Record payload must not be empty"),
                            ({"title": [1]}, "Record field value must be scalar or null: title"),
                            ({" title": "x"}, "Record field name has whitespace: ' title'")):
            assert box.call("anon", "POST", SPECS, body) == (400, {"status": "error", "error": error})
        assert refusal(box.call("anon", "POST", SPECS, {"title": "x"})) == (403, "forbidden")
        # An update asks the collection-level question first, so the same body is a 403.
        assert refusal(box.call("anon", "PUT", f"{SPECS}/a", [1])) == (403, "forbidden")


def test_a_policy_that_cannot_be_read_refuses_every_write(tmp_path):
    """Pins S11."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        (box.data_dir / "permissions" / "policy.json").write_text("{not json")
        for method, path, body in (("POST", SPECS, {"id": "b", "title": "t"}), ("PUT", f"{SPECS}/a", {"title": "u"}),
                                   ("DELETE", f"{SPECS}/a", None)):
            assert box.call("ann", method, path, body)[0] == 503, method
        assert stored(box, "specs", "a")["title"] == "t"


def test_with_enforcement_off_only_the_admin_token_writes(tmp_path):
    """Pins S12, S14 (the admin token and a field it may not edit)."""
    with sandbox(tmp_path, enforce=False) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t"}) == \
            (401, {"status": "error", "error": "Unauthorized"})
        assert box.call("admin", "POST", SPECS, {"id": "a", "title": "t", "secret": "s"})[0] == 201


def test_under_enforcement_a_field_permission_binds_the_admin_token_too(tmp_path):
    """Pins S14. Open question: the same request is accepted with enforcement off."""
    with sandbox(tmp_path) as box:
        status, body = box.call("admin", "POST", SPECS, {"id": "a", "title": "t", "secret": "s"})
        assert (status, body["code"], body["denied_fields"]) == (403, "forbidden", ["secret"])


# Which refusal wins when a create breaks two rules: (who, body, status, code,
# the start of the error). The list is in pipeline order.
CREATE_PRECEDENCE = [
    ("permission before field permission", "bob", {"id": "x", "title": "t", "owner_id": "ann", "secret": "s"},
     403, "forbidden", "no matching role rule"),
    ("field permission before requires", "ann", {"id": "x", "title": "t", "secret": "s", "parent_id": "pb"},
     403, "forbidden", "Record field 'secret' is not editable"),
    ("requires before the hook", "ann", {"id": "x", "title": "hook-refuse", "parent_id": "pb"},
     400, None, "Record field 'parent_id' references a missing record"),
    ("the hook before validation", "ann", {"id": "x", "title": "hook-refuse", "qty": "abc"},
     422, "hook_rejected", "the hook refuses"),
    ("the first declared field first", "ann", {"id": "x", "title": "", "qty": "abc"},
     400, None, "Record field 'title' is required"),
    ("every field's own checks before required_when", "ann",
     {"id": "x", "title": "t", "status": "approved", "day": "soon"},
     400, None, "Record field 'day' must be a date"),
    ("a value before a computed value", "ann", {"id": "x", "title": "t", "qty": "95", "price": "0"},
     400, None, "Record field 'price' must be greater than 0"),
    ("validation before a duplicate id", "ann", {"id": "taken", "title": "t", "qty": "abc"},
     400, None, "Record field 'qty' must be an integer"),
    ("an unstorable value before a type", "ann", {"id": "x", "title": "t\x00", "qty": "abc"},
     400, None, "Record field 'title' contains a NUL byte"),
    ("validation before unique", "ann", {"id": "x", "title": "", "code": "k1"},
     400, None, "Record field 'title' is required"),
    ("a duplicate id before unique", "ann", {"id": "taken", "title": "t", "code": "K1 "},
     409, None, "Record already exists: specs/taken"),
    ("unique before the locked check", "ann", {"id": "x", "title": "check-refuse", "code": "K1"},
     409, "unique_violation", "Another specs record already has this code"),
    ("the locked check last", "ann", {"id": "x", "title": "check-refuse"},
     409, "check_refused", "the check refuses"),
]


@pytest.mark.parametrize("label,who,body,status,code,error", CREATE_PRECEDENCE, ids=[c[0] for c in CREATE_PRECEDENCE])
def test_which_refusal_wins_on_a_create(tmp_path, label, who, body, status, code, error):
    """Pins S12, S13, S14, S15, S16, S17, S18, S40, S41, S61."""
    with sandbox(tmp_path) as box:
        people(box, "ann", "bob")
        box.call("bob", "POST", PARENTS, {"id": "pb", "label": "B", "owner_id": "bob"})
        assert box.call("ann", "POST", SPECS, {"id": "taken", "title": "t", "code": "k1"})[0] == 201
        answer_status, answer = box.call(who, "POST", SPECS, body)
        assert (answer_status, answer.get("code")) == (status, code), answer
        assert answer["error"].startswith(error), answer["error"]
        if code == "check_refused":
            assert answer["check"] == "gate"
        if code == "unique_violation":
            assert (answer["fields"], answer["scope"]) == (["code"], [])


def test_the_hook_sees_the_record_before_computed_fields_and_validation(tmp_path):
    """Pins S16, S70: the hook's transform is what is computed and validated."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        status, body = box.call("ann", "POST", SPECS, {"id": "a", "title": "hook-forty", "qty": "1"})
        assert (status, body["record"]["qty"], body["record"]["double_qty"]) == (201, "40", "80")


UPDATE_PRECEDENCE = [
    ("collection permission before the lookup", "anon", "missing", {"qty": "1"}, 403, "forbidden",
     "no matching role rule"),
    ("a missing record before the body's values", "ann", "missing", {"qty": "abc"}, 404, None,
     "Record not found: specs/missing"),
    ("the stored row's permission", "bob", "locked", {"qty": "1"}, 403, "forbidden", "no matching role rule"),
    ("a stale revision before validation", "ann", "locked", {"expected_rev": "stale", "qty": "abc"}, 409, "conflict",
     "Record specs/locked has changed since it was read"),
    ("validation before locked_when", "ann", "locked", {"qty": "abc"}, 400, None,
     "Record field 'qty' must be an integer"),
    ("an enum value before its transition", "ann", "locked", {"status": "gone"}, 400, None,
     "Record field 'status' must be one of"),
    ("a transition before locked_when", "ann", "locked", {"status": "draft", "qty": "5"}, 403, "forbidden",
     "Record field 'status' cannot move from 'approved' to 'draft' for this subject"),
    ("a type before an unstorable value", "ann", "locked", {"title": "t\x00", "qty": "abc"}, 400, None,
     "Record field 'qty' must be an integer"),
    ("locked_when before unique", "ann", "locked", {"code": "k1"}, 409, "record_locked",
     "This specs record is locked while status is approved: code cannot be changed."),
    ("unique before the locked check", "ann", "open", {"title": "check-refuse", "code": "K1"}, 409,
     "unique_violation", "Another specs record already has this code"),
    ("the locked check last", "ann", "open", {"title": "check-refuse"}, 409, "check_refused", "the check refuses"),
    ("the id may not change", "ann", "open", {"id": "other"}, 400, None, "Record id cannot be changed"),
]


@pytest.mark.parametrize("label,who,record_id,body,status,code,error", UPDATE_PRECEDENCE,
                         ids=[c[0] for c in UPDATE_PRECEDENCE])
def test_which_refusal_wins_on_an_update(tmp_path, label, who, record_id, body, status, code, error):
    """Pins S20, S21, S22, S27, S40, S61."""
    with sandbox(tmp_path) as box:
        people(box, "ann", "bob")
        box.call("ann", "POST", SPECS, {"id": "taken", "title": "t", "code": "k1"})
        box.call("ann", "POST", SPECS, {"id": "open", "title": "t"})
        # Approved, so frozen but for status and note; its lvl is low, so the
        # guarded move back to draft fails.
        box.call("ann", "POST", SPECS, {"id": "locked", "title": "t", "code": "lk"})
        assert box.call("ann", "PUT", f"{SPECS}/locked", {"status": "approved", "note": "n"})[0] == 200
        answer_status, answer = box.call(who, "PUT", f"{SPECS}/{record_id}", body)
        assert (answer_status, answer.get("code")) == (status, code), answer
        assert answer["error"].startswith(error), answer["error"]


def test_an_empty_update_is_refused_and_the_urls_own_id_may_be_sent(tmp_path):
    """Pins S22."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        assert box.call("ann", "PUT", f"{SPECS}/a", {}) == \
            (400, {"status": "error", "error": "Record payload must not be empty"})
        assert box.call("ann", "PUT", f"{SPECS}/a", {"id": "a", "title": "u"})[1]["record"]["title"] == "u"


def test_a_guarded_move_is_judged_on_the_stored_row_and_the_admin_token_is_not_exempt(tmp_path):
    """Pins S27 (guards). Open question: the admin token, which every rule
    lets through, is refused a guarded move that does not name it."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        status, body = box.call("admin", "PUT", f"{SPECS}/a", {"status": "archived"})
        assert (status, body["code"]) == (403, "forbidden")
        assert box.call("ann", "PUT", f"{SPECS}/a", {"status": "archived"})[0] == 200


def test_a_create_may_start_in_any_state_and_a_storage_writer_skips_guards_not_the_map(tmp_path):
    """Pins S27 (transitions on create), S55."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "status": "archived"})[0] == 201
        object_records.create_collection_record("specs", {"id": "b", "title": "t", "owner_id": "ann"},
                                                base_dir=box.data_dir)
        assert object_records.update_collection_record(
            "specs", "b", {"status": "archived"}, base_dir=box.data_dir)["status"] == "archived"
        with pytest.raises(object_records.InvalidRecordPayloadError, match="cannot move from 'archived'"):
            object_records.update_collection_record("specs", "b", {"status": "draft"}, base_dir=box.data_dir)


def test_a_caller_with_a_row_filtered_grant_can_tell_a_missing_id_from_a_forbidden_one(tmp_path):
    """Pins S21. Open question: a read answers 404 for both."""
    with sandbox(tmp_path) as box:
        people(box, "ann", "bob")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t"})
        assert refusal(box.call("bob", "PUT", f"{SPECS}/a", {"qty": "1"})) == (403, "forbidden")
        assert refusal(box.call("bob", "PUT", f"{SPECS}/nope", {"qty": "1"})) == (404, None)
        assert refusal(box.call("bob", "DELETE", f"{SPECS}/a")) == (403, "forbidden")
        assert refusal(box.call("bob", "DELETE", f"{SPECS}/nope")) == (404, None)
        assert refusal(box.call("bob", "GET", f"{SPECS}/a")) == (404, None)


def test_a_delete_asks_the_hook_before_locked_when_and_the_locked_check_last(tmp_path):
    """Pins S30, S40 (delete)."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "hook-keep"})
        box.call("ann", "PUT", f"{SPECS}/a", {"status": "approved", "note": "n"})
        assert refusal(box.call("ann", "DELETE", f"{SPECS}/a")) == (422, "hook_rejected")
        box.call("ann", "POST", SPECS, {"id": "b", "title": "t"})
        box.call("ann", "PUT", f"{SPECS}/b", {"status": "approved", "note": "n"})
        status, body = box.call("ann", "DELETE", f"{SPECS}/b")
        assert (status, body["code"], body["fields"]) == (409, "record_locked", [])
        box.call("ann", "POST", SPECS, {"id": "c", "title": "check-keep"})
        status, body = box.call("ann", "DELETE", f"{SPECS}/c")
        assert (status, body["code"], body["check"]) == (409, "check_refused", "gate")


# --- 5. inside and outside the lock ------------------------------------------------


def test_locked_when_is_judged_on_the_row_under_the_lock(tmp_path):
    """Pins S53. A storage-level writer approves the row between this
    request's gates and its write lock (the hook makes that write, so the
    interleaving is exact, not a race the test has to win). The request is
    refused as a changed row, its retry as an edit to the approved row."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "1"})
        status, body = box.call("ann", "PUT", f"{SPECS}/a", {"title": "race-approve", "qty": "2"})
        assert (status, body["code"]) == (409, "conflict")
        assert stored(box, "specs", "a")["status"] == "approved"
        status, body = box.call("ann", "PUT", f"{SPECS}/a", {"qty": "2"})
        assert (status, body["code"]) == (409, "record_locked")
        assert stored(box, "specs", "a")["qty"] == "1"


def test_a_row_that_changes_after_its_gates_is_refused_as_a_conflict(tmp_path):
    """Pins S52, S61. A storage-level writer gives ann's row to bob between
    the gates of ann's request and its write lock (from the hook, so the
    interleaving is exact). Neither her update nor her delete lands; both
    are a retryable 409 conflict, and her retry is judged on bob's row."""
    with sandbox(tmp_path) as box:
        people(box, "ann", "bob")
        box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "qty": "1"})
        status, body = box.call("ann", "PUT", f"{SPECS}/b", {"title": "race-give", "qty": "2"})
        assert stored(box, "specs", "b")["owner_id"] == "bob"
        assert (status, body.get("code"), stored(box, "specs", "b")["qty"]) == (409, "conflict", "1")
        assert body["error"] == "Record specs/b changed while this request was being checked; read it again and retry."
        assert refusal(box.call("ann", "PUT", f"{SPECS}/b", {"qty": "2"})) == (403, "forbidden")

        box.call("ann", "POST", SPECS, {"id": "d", "title": "race-give"})
        assert refusal(box.call("ann", "DELETE", f"{SPECS}/d")) == (409, "conflict")
        assert stored(box, "specs", "d")["owner_id"] == "bob"
        assert refusal(box.call("ann", "DELETE", f"{SPECS}/d")) == (403, "forbidden")


def test_a_write_is_refused_when_the_row_under_the_lock_is_not_the_judged_row(tmp_path):
    """Pins S52 at storage: judged_rev is checked under the lock for update and
    delete, and a refusal writes nothing."""
    with sandbox(tmp_path) as box:
        object_records.create_collection_record("specs", {"id": "a", "title": "t", "owner_id": "ann"},
                                                base_dir=box.data_dir)
        judged = object_records.compute_record_rev(stored(box, "specs", "a"))
        object_records.update_collection_record("specs", "a", {"qty": "5"}, base_dir=box.data_dir)
        with pytest.raises(object_records.RecordChangedError):
            object_records.update_collection_record("specs", "a", {"qty": "6"}, base_dir=box.data_dir,
                                                    judged_rev=judged)
        with pytest.raises(object_records.RecordChangedError):
            object_records.delete_collection_record("specs", "a", base_dir=box.data_dir, judged_rev=judged)
        assert stored(box, "specs", "a")["qty"] == "5"
        current = object_records.compute_record_rev(stored(box, "specs", "a"))
        assert object_records.update_collection_record("specs", "a", {"qty": "6"}, base_dir=box.data_dir,
                                                       judged_rev=current)["qty"] == "6"
        current = object_records.compute_record_rev(stored(box, "specs", "a"))
        object_records.delete_collection_record("specs", "a", base_dir=box.data_dir, judged_rev=current)
        with pytest.raises(object_records.RecordNotFoundError):
            stored(box, "specs", "a")


def test_a_relation_is_checked_without_its_targets_lock(tmp_path):
    """Pins S54: a create pointing at a tag completes while another writer
    holds the tags file lock, so nothing stops the tag being deleted between
    the existence check and the append."""
    with sandbox(tmp_path) as box:
        box.call("admin", "POST", TAGS, {"id": "t1", "name": "x"})
        held, release = threading.Event(), threading.Event()

        def hold():
            with object_records._records_file_lock(object_records.collection_records_file("tags", box.data_dir)):
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert held.wait(5)
            done = []
            writer = threading.Thread(target=lambda: done.append(object_records.create_collection_record(
                "specs", {"id": "a", "title": "t", "tag_id": "t1"}, base_dir=box.data_dir)))
            writer.start()
            writer.join(5)
            assert done, "the create waited for the target collection's lock"
        finally:
            release.set()
            holder.join(5)


def test_a_deleted_target_leaves_a_pointer_that_blocks_every_later_update(tmp_path):
    """Pins S54, S80 (relations). Open question."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("admin", "POST", TAGS, {"id": "t1", "name": "x"})
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "tag_id": "t1"})
        assert box.call("admin", "DELETE", f"{TAGS}/t1")[0] == 200
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "u"}) == \
            (400, {"status": "error", "error": "Record field 'tag_id' references a missing record: tags/t1"})
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "u", "tag_id": ""})[0] == 200


# --- 6. what a refusal guarantees ---------------------------------------------------


def _files(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


# What a refused write may still leave: empty lock files, the permission audit
# line, the hook's execution log line, and the server's metrics sample (one row
# per interval, written by whichever request arrives after the interval ends, so
# a slow run can land it on the refused request). Nothing a reader of the data sees.
MAY_CHANGE = re.compile(
    r"(^|/)\.[^/]*\.lock$|^\.locks/|^permissions/audit\.jsonl$|^logs/hook_specs/|^metrics/history\.tsv$")

REFUSED = [
    ("validation", "POST", "", {"id": "x", "title": "", "qty": "3", "parent_id": "p1"}),
    ("the hook", "POST", "", {"id": "x", "title": "hook-refuse", "qty": "3", "parent_id": "p1"}),
    ("unique", "POST", "", {"id": "x", "title": "t", "code": "k1", "qty": "3", "parent_id": "p1"}),
    ("a locked check", "POST", "", {"id": "x", "title": "check-refuse", "qty": "3", "parent_id": "p1"}),
    ("a field permission", "POST", "", {"id": "x", "title": "t", "secret": "s", "parent_id": "p1"}),
    ("locked_when", "PUT", "/held", {"qty": "9"}),
    ("a transition", "PUT", "/held", {"status": "gone"}),
    ("a locked delete", "DELETE", "/held", None),
]


@pytest.mark.parametrize("label,method,suffix,body", REFUSED, ids=[c[0] for c in REFUSED])
def test_a_refusal_writes_no_record_change_index_or_rollup_and_publishes_nothing(
        tmp_path, monkeypatch, label, method, suffix, body):
    """Pins S60."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", PARENTS, {"id": "p1", "label": "P", "owner_id": "ann"})
        box.call("ann", "POST", SPECS, {"id": "held", "title": "t", "code": "k1", "qty": "2", "parent_id": "p1"})
        box.call("ann", "PUT", f"{SPECS}/held", {"status": "approved", "note": "n"})
        published = []
        monkeypatch.setattr(object_server, "_publish_record_change_event",
                            lambda change, record=None: published.append(change))
        before = _files(box.data_dir)
        status, _ = box.call("ann", method, SPECS + suffix, body)
        assert status >= 400
        after = _files(box.data_dir)
        changed = [name for name in sorted(set(before) | set(after)) if before.get(name) != after.get(name)]
        assert [name for name in changed if not MAY_CHANGE.search(name)] == []
        assert published == []
        assert stored(box, "parents", "p1")["total"] == "2"
        # The same write, allowed, does change those files and publish.
        assert box.call("ann", "POST", SPECS, {"id": "y", "title": "t", "qty": "3", "parent_id": "p1"})[0] == 201
        assert len(published) == 1 and stored(box, "parents", "p1")["total"] == "5"


# --- 7. computed fields, formulas and rollups --------------------------------------


def test_a_computed_result_is_validated_like_any_value(tmp_path):
    """Pins S72: headroom = 100 - qty must be at least 10."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "95"}) == \
            (400, {"status": "error", "error": "Record field 'headroom' is below min"})
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "90"})[1]["record"]["headroom"] == "10"
        # A blank operand breaks the formula: blank, and blank is not checked.
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t"})[1]["record"]["headroom"] == ""


def test_a_client_may_not_send_a_read_only_field_even_blank(tmp_path):
    """Pins S73."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "created_at": ""})[1]["error"] == \
            "Record field 'created_at' is computed or read-only and cannot be written"


def test_a_rollup_refresh_the_parent_refuses_is_dropped_and_the_child_stands(tmp_path):
    """Pins S74, S76. Open question: the parent's total is stale and nothing says so."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", PARENTS, {"id": "frozen", "label": "frozen-total", "owner_id": "ann"})
        box.call("ann", "POST", PARENTS, {"id": "open", "label": "open", "owner_id": "ann"})
        assert box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "7", "parent_id": "frozen"})[0] == 201
        assert box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "qty": "7", "parent_id": "open"})[0] == 201
        assert stored(box, "parents", "frozen")["total"] == "0"
        assert stored(box, "parents", "open")["total"] == "7"


# --- 8. a partial update ------------------------------------------------------------


def test_an_update_validates_the_whole_row_it_would_store(tmp_path):
    """Pins S80 (validation): a row that breaks a bound declared after it was
    written is refused on an edit that does not touch the field."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "50"})
        schema = json.loads(json.dumps(object_schemas.get_schema("specs", base_dir=box.data_dir)))
        for field in schema["fields"]:
            if field["name"] == "qty":
                field["validation"] = {"min": 0, "max": 10}
        object_schemas.replace_schema("specs", schema, base_dir=box.data_dir)
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "u"})[1]["error"] == "Record field 'qty' is above max"


def test_requires_is_asked_only_of_a_pointer_the_update_changes(tmp_path):
    """Pins S80 (requires)."""
    with sandbox(tmp_path) as box:
        people(box, "ann", "bob")
        box.call("ann", "POST", PARENTS, {"id": "p1", "label": "P", "owner_id": "ann"})
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "parent_id": "p1"})
        object_records.update_collection_record("parents", "p1", {"owner_id": "bob"}, base_dir=box.data_dir)
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "u"})[0] == 200
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "v", "parent_id": "p1"})[0] == 200
        box.call("ann", "POST", PARENTS, {"id": "p2", "label": "Q", "owner_id": "ann"})
        object_records.update_collection_record("parents", "p2", {"owner_id": "bob"}, base_dir=box.data_dir)
        assert box.call("ann", "PUT", f"{SPECS}/a", {"parent_id": "p2"})[1]["error"] == \
            "Record field 'parent_id' references a missing record: parents/p2"


def test_requires_refuses_a_target_the_writer_may_read_but_not_update(tmp_path):
    """Pins S15 (requires: unreadable is missing, readable but not updatable is a 403)."""
    readable = {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "parents",
                "reason": "everyone sees parents"}
    with sandbox(tmp_path, rules=[readable]) as box:
        people(box, "ann", "bob")
        box.call("bob", "POST", PARENTS, {"id": "pb", "label": "B", "owner_id": "bob"})
        status, body = box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "parent_id": "pb"})
        assert (status, body["code"], body["field"]) == (403, "forbidden", "parent_id")


def test_an_update_that_changes_no_value_does_not_run_a_locked_check(tmp_path):
    """Pins S80 (locked_checks): the check runs when any value of the row,
    computed ones included, would differ; it is then handed the whole row."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "qty": "1"})

        def unchecked(schema):
            schema.pop("locked_checks", None)
        _with_schema(box, unchecked, lambda: object_records.update_collection_record(
            "specs", "a", {"title": "check-refuse"}, base_dir=box.data_dir))
        assert box.call("ann", "PUT", f"{SPECS}/a", {"title": "check-refuse", "qty": "1"})[0] == 200
        assert refusal(box.call("ann", "PUT", f"{SPECS}/a", {"qty": "2"})) == (409, "check_refused")


def test_unique_and_locked_when_count_only_what_the_update_changes(tmp_path):
    """Pins S80 (unique, locked_when, transitions): a key sent back with other
    spacing or case is the same key, and a frozen field or a state sent back
    unchanged is no change."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "a", "title": "t", "code": "k1", "qty": "1"})
        box.call("ann", "PUT", f"{SPECS}/a", {"status": "approved", "note": "n"})
        # status sent back unchanged is no move, though approved -> approved is not listed.
        status, body = box.call("ann", "PUT", f"{SPECS}/a", {"title": "t", "qty": "1", "note": "m",
                                                               "status": "approved"})
        assert status == 200
        box.call("ann", "POST", SPECS, {"id": "b", "title": "t", "code": "k2"})
        assert box.call("ann", "PUT", f"{SPECS}/b", {"code": " K2 "})[0] == 200


# --- 9. time -------------------------------------------------------------------------


class _Clock(datetime):
    """datetime with a fixed now(): 2026-06-15 03:00 UTC."""

    FIXED = datetime(2026, 6, 15, 3, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.FIXED.astimezone(tz) if tz else cls.FIXED.replace(tzinfo=None)


def _local_zone(name: str):
    """Set the process time zone (POSIX TZ string, no tz database needed);
    return a function that puts it back."""
    previous = os.environ.get("TZ")
    os.environ["TZ"] = name
    time.tzset()

    def restore():
        if previous is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous
        time.tzset()
    return restore


def test_created_at_is_stamped_from_the_utc_clock_whatever_the_servers_zone(tmp_path, monkeypatch):
    """Pins S90."""
    data = tmp_path / "data"
    for name, kind in (("stamps", "datetime"), ("days", "date")):
        object_schemas.replace_schema(name, {"name": name, "fields": [
            {"name": "id"}, {"name": "created_at", "type": kind, "read_only": True}]}, base_dir=data)
    monkeypatch.setattr(object_records, "datetime", _Clock)
    restore = _local_zone("AOE+12")   # local time is UTC-12: 2026-06-14 15:00
    try:
        stamp = object_records.create_collection_record("stamps", {"id": "a"}, base_dir=data)["created_at"]
        day = object_records.create_collection_record("days", {"id": "a"}, base_dir=data)["created_at"]
        kept = object_records.create_collection_record("stamps", {"id": "b", "created_at": "2020-01-01"},
                                                       base_dir=data, preserve_read_only=True)["created_at"]
    finally:
        restore()
    assert stamp == "2026-06-15T03:00:00Z"
    assert day == "2026-06-15"
    assert kept == "2020-01-01"


def test_a_rule_window_reads_a_bound_without_an_offset_as_utc(tmp_path):
    """Pins S91."""
    subject = object_permissions.PermissionSubject(user_id="ann")

    def allowed(at, **window):
        policy = object_permissions.PermissionPolicy(access_mode="role_based", rules=(
            object_permissions.PermissionRule.allow("user:ann", ["read"], collection="specs", **window),))
        return object_permissions.check_permission(subject, "read", policy=policy, collection="specs",
                                                   now=at).allowed

    midnight = datetime(2026, 7, 1, tzinfo=timezone.utc)
    second_before = datetime(2026, 6, 30, 23, 59, 59, tzinfo=timezone.utc)
    for bound in ("2026-07-01", "2026-07-01T00:00:00", "2026-07-01T00:00:00Z", "2026-07-01T02:00:00+02:00"):
        assert allowed(second_before, expires_at=bound) and not allowed(midnight, expires_at=bound), bound
        assert allowed(midnight, valid_from=bound) and not allowed(second_before, valid_from=bound), bound
    restore = _local_zone("AOE+12")
    try:
        assert not allowed(midnight, expires_at="2026-07-01T00:00:00")
    finally:
        restore()


def test_an_ordered_comparison_reads_dates_and_datetimes_in_utc():
    """Pins S92 at the engine function rules, guards and attention counts share."""
    subject = object_permissions.PermissionSubject(user_id="ann")

    def matches(stored, op, value):
        return object_permissions.record_matches_filter({"f": stored}, {"f": {"op": op, "value": value}}, subject)

    for stored in ("2026-05-01T10:00:00Z", "2026-05-01T10:00:00+00:00", "2026-05-01T10:00:00"):
        assert matches(stored, "gte", "2000-01-01") and matches(stored, "gt", "2000-01-01"), stored
        assert matches(stored, "lte", "2999-01-01") and matches(stored, "lt", "2999-01-01"), stored
        assert not matches(stored, "lt", "2000-01-01") and not matches(stored, "gt", "2999-01-01"), stored
        # A date alone is UTC midnight, either way round.
        assert matches(stored, "gte", "2026-05-01") and matches(stored, "lt", "2026-05-02"), stored
        assert matches("2026-05-01", "lte", stored) and not matches("2026-05-01", "gte", stored), stored
    # No offset is UTC, so a naive and a zoned value are the same instant.
    assert matches("2026-05-01T10:00:00", "gte", "2026-05-01T10:00:00Z")
    assert matches("2026-05-01T10:00:00", "lte", "2026-05-01T10:00:00Z")
    assert matches("2026-05-01T10:00:00Z", "gt", "2026-05-01T11:00:00+05:00")   # 06:00 UTC
    assert matches("2026-05-01", "lt", "2026-05-02")
    assert matches("9", "lt", "10")                                          # numbers before text
    assert not matches("2026-05-01T10:00:00Z", "eq", "2026-05-01T10:00:00+00:00")   # eq is the text


def test_a_value_that_cannot_be_compared_matches_no_allow_and_holds_a_deny():
    """Pins S95 at the engine function, in both readings."""
    subject = object_permissions.PermissionSubject(user_id="ann")
    cases = [  # (stored value or MISSING, bound)
        ("", "2026-01-01"), ("soon", "2026-01-01"), (None, "2026-01-01"), ("", "3"), ("abc", "3"),
        ("2026-05-01", "3"), ("7", "$account_id"), ("7", "$accessible_projects"),
    ]
    for stored, bound in cases:
        record = {} if stored is None else {"f": stored}
        for op in ("gte", "gt", "lte", "lt"):
            row_filter = {"f": {"op": op, "value": bound}}
            assert object_permissions.record_matches_filter(record, row_filter, subject) is False, (stored, bound)
            assert object_permissions._record_matches_filter(record, row_filter, subject, unknown=True), \
                (stored, bound)
            # The deny's other conditions still decide: one that is false spares the row.
            spared = {**row_filter, "owner_id": "bob"}
            assert not object_permissions._record_matches_filter(
                {**record, "owner_id": "ann"}, spared, subject, unknown=True), (stored, bound)
    # A plain-text bound is compared as text, as before: it can always be judged.
    assert object_permissions.record_matches_filter({"f": "apple"}, {"f": {"op": "lt", "value": "b"}}, subject)
    assert not object_permissions._record_matches_filter(
        {"f": "cherry"}, {"f": {"op": "lt", "value": "b"}}, subject, unknown=True)


def test_an_ordered_comparison_of_two_numbers_is_a_float_comparison():
    """Pins S94: two integers a formula tells apart compare equal here."""
    subject = object_permissions.PermissionSubject(user_id="ann")
    record = {"f": "9007199254740993"}
    assert not object_permissions.record_matches_filter(record, {"f": {"op": "gt", "value": "9007199254740992"}},
                                                        subject)
    assert object_permissions.record_matches_filter(record, {"f": {"op": "lte", "value": "9007199254740992"}},
                                                    subject)


DATED_RULES = [
    {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "specs",
     "row_filter": {"when_at": {"op": "gte", "value": "2000-01-01"}}, "reason": "dated rows are public"},
    {"effect": "deny", "principal": "registered", "actions": ["update"], "collection": "specs",
     "row_filter": {"when_at": {"op": "lt", "value": "2999-01-01"}}, "reason": "dated rows are settled"},
]


def test_a_date_bound_grants_and_refuses_a_naive_datetime(tmp_path):
    """Pins S92 over HTTP: the half that works."""
    with sandbox(tmp_path, rules=DATED_RULES) as box:
        people(box, "ann", "bob")
        object_records.create_collection_record(
            "specs", {"id": "naive", "title": "t", "owner_id": "ann", "when_at": "2026-05-01T10:00:00"},
            base_dir=box.data_dir)
        assert box.call("bob", "GET", f"{SPECS}/naive")[0] == 200
        assert refusal(box.call("ann", "PUT", f"{SPECS}/naive", {"title": "u"})) == (403, "forbidden")


def test_a_date_bound_grants_on_a_zoned_datetime_as_an_instant(tmp_path):
    """Pins S92 over HTTP: an allow with a date bound matches a value carrying
    a zone by comparing instants (the date is UTC midnight)."""
    with sandbox(tmp_path, rules=DATED_RULES) as box:
        people(box, "ann", "bob")
        object_records.create_collection_record(
            "specs", {"id": "zoned", "title": "t", "owner_id": "ann", "when_at": "2026-05-01T10:00:00Z"},
            base_dir=box.data_dir)
        assert box.call("bob", "GET", f"{SPECS}/zoned")[0] == 200


def test_a_date_bound_deny_refuses_a_zoned_datetime(tmp_path):
    """Pins S92: a deny with a date bound refuses a row stamped with a zone,
    the shape this engine stamps created_at in."""
    with sandbox(tmp_path, rules=DATED_RULES) as box:
        people(box, "ann")
        object_records.create_collection_record(
            "specs", {"id": "zoned", "title": "t", "owner_id": "ann", "when_at": "2026-05-01T10:00:00Z"},
            base_dir=box.data_dir)
        assert refusal(box.call("ann", "PUT", f"{SPECS}/zoned", {"title": "u"})) == (403, "forbidden")
        assert stored(box, "specs", "zoned")["title"] == "t"


def test_a_row_the_date_bound_cannot_judge_is_not_granted_and_stays_denied(tmp_path):
    """Pins S95 over HTTP: a blank when_at is neither before nor after a date,
    so the allow does not grant it and the deny refuses it; a deny whose
    other condition is false still spares it."""
    spared = [{**DATED_RULES[0]}, {**DATED_RULES[1], "row_filter": {**DATED_RULES[1]["row_filter"],
                                                                    "lvl": "settled"}}]
    with sandbox(tmp_path, rules=DATED_RULES) as box:
        people(box, "ann", "bob")
        box.call("ann", "POST", SPECS, {"id": "blank", "title": "t"})
        assert box.call("bob", "GET", f"{SPECS}/blank")[0] == 404
        assert refusal(box.call("ann", "PUT", f"{SPECS}/blank", {"title": "u"})) == (403, "forbidden")
    with sandbox(tmp_path / "spared", rules=spared) as box:
        people(box, "ann")
        box.call("ann", "POST", SPECS, {"id": "blank", "title": "t"})
        assert box.call("ann", "PUT", f"{SPECS}/blank", {"title": "u"})[0] == 200


def test_guards_attention_and_list_filters_read_a_date_bound_in_utc(tmp_path):
    """Pins S92, S95 at the other places an ordered condition is judged: an
    attention count and a list filter. A transition guard cannot hold one."""
    with sandbox(tmp_path) as box:
        people(box, "ann")
        for record_id, when_at in (("z", "2026-05-01T10:00:00Z"), ("o", "2026-05-01T23:30:00-05:00"),
                                   ("blank", "")):
            box.call("ann", "POST", SPECS, {"id": record_id, "title": "t", "when_at": when_at})
        # A list filter: o is 04:30 UTC on 2 May.
        status, body = box.call("ann", "GET", f"{SPECS}?when_at.gte=2026-05-02")
        assert status == 200 and [row["id"] for row in body["records"]] == ["o"]
        status, body = box.call("ann", "GET", f"{SPECS}?when_at.lt=2026-05-02")
        assert status == 200 and [row["id"] for row in body["records"]] == ["z"]
        # An attention count.
        compiled = object_attention._split_where(object_attention.parse_where(
            {"when_at": {"op": "lt", "value": "2026-05-02"}}, require_equality=False))
        rows = [stored(box, "specs", record_id) for record_id in ("z", "o", "blank")]
        now = datetime(2026, 6, 1, tzinfo=timezone.utc)
        assert [row["id"] for row in rows
                if object_attention._matches(row, compiled, None, now=now, today=now.date())] == ["z"]
        # A transition guard's `when` takes equality conditions only, so an
        # ordered condition never reaches a guard.
        def guarded(schema):
            for field in schema["fields"]:
                if field["name"] == "status":
                    field["transitions"]["draft"] = [
                        {"to": "archived", "when": {"when_at": {"op": "lt", "value": "2026-05-02"}}}]
        with pytest.raises(ValueError, match="'when' values must be non-empty strings"):
            _with_schema(box, guarded, lambda: None)


def test_older_than_days_ages_a_date_against_the_servers_local_date(tmp_path):
    """Pins S93: at 06:00 UTC on 15 June it is still 14 June twelve hours west,
    so a date of 7 June is 7 days old there and 8 days old in UTC."""
    now = datetime(2026, 6, 15, 6, 0, tzinfo=timezone.utc)
    compiled = object_attention._split_where(object_attention.parse_where(
        {"day": {"op": "older_than_days", "value": 8}}, require_equality=False))

    def older(value):
        today = now.astimezone().date()
        return object_attention._matches({"day": value}, compiled, None, now=now, today=today)

    restore = _local_zone("AOE+12")
    try:
        west = older("2026-06-07")
        west_stamp = older("2026-06-07T06:00:00Z")
    finally:
        restore()
    restore = _local_zone("UTC0")
    try:
        utc = older("2026-06-07")
    finally:
        restore()
    assert (west, utc) == (False, True)
    assert west_stamp is True, "a datetime is aged from the UTC instant wherever the server is"


# --- the page and its tests ----------------------------------------------------------


def _statements(text: str) -> list[str]:
    return re.findall(r"^\*\*(S\d+)\.\*\*", text, flags=re.MULTILINE)


def test_every_statement_in_the_document_is_pinned():
    """Every numbered statement is named by a test here or cited, with a test
    that exists, in the page's table of older tests."""
    text = DOC.read_text(encoding="utf-8")
    statements = _statements(text)
    assert statements and len(statements) == len(set(statements)), "statement numbers repeat"
    here = set()
    for name, function in globals().items():
        if name.startswith("test_") and callable(function) and function.__doc__:
            here.update(re.findall(r"\bS\d+\b", function.__doc__.split("\n\n")[0]))
    cited = set()
    for ids, path, test in re.findall(r"^\| ([S\d, ]+) \| `(tests/[\w/]+\.py)::(test_\w+)` \|", text,
                                      flags=re.MULTILINE):
        source = (ROOT / path).read_text(encoding="utf-8")
        assert re.search(rf"^def {test}\(", source, flags=re.MULTILINE), f"{path}::{test} does not exist"
        cited.update(part.strip() for part in ids.split(","))
    missing = [statement for statement in statements if statement not in here | cited]
    assert not missing, f"statements no test pins: {missing}"
    unknown = sorted((here | cited) - set(statements), key=lambda s: int(s[1:]))
    assert not unknown, f"tests name statements the page does not have: {unknown}"
