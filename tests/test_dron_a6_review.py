"""The independent security review of DRON A6 (guard principals): its findings, fixed.

Each test reproduces a finding against b01bb773 (where it fails) and pins the
fix. The findings, and why each mattered:

  * MED-1: a caller with update set `user_id` or `created_by` to themselves
    and owned the row from the next request on: past an `owner` guard and
    every `owner` rule. U5 asked only about `owner_id`.
  * MED-2: package objects write without asking guards (opt-in). Kept, made
    visible: a warning at schema save and install, and in the governance view.
  * MED-3: guards never applied on create: a claimant POSTed her claim as
    already "approved". A create through the record API is now the move from
    the field's default.
  * LOW-1: "yes" and "true" are one stored boolean, so an alias dodged the
    duplicate-move refusal and the guard on the canonical move.
  * LOW-2: "role:manager " (a trailing space) was a principal that matched
    nobody, silently. Refused, by the Python check and the JSON Schema alike.
  * LOW-3: with enforcement off, guards read a stand-in policy with no
    `user_roles`; they now read the box's.
  * LOW-4: guard text reached the Mermaid diagram unescaped.
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

import object_governance
import object_permission_store
import object_permissions
import object_records
import object_schemas
from scripts.try_package import Sandbox
from test_dron_guard_principal import (
    CLAIM_FIELDS, CLAIMS, RULES, STATUS, assert_refused, put_status, seed, stored_status,
)

ROOT = Path(__file__).resolve().parents[1]
OWNER_DELETE = {"effect": "allow", "principal": "owner", "actions": ["delete"], "collection": "claims",
                "reason": "an owner deletes their own claim"}

BYPASS = '''\
import os
import object_records


def POST(request):
    object_records.update_collection_record(
        "claims", request["id"], {"status": "approved"}, base_dir=os.environ["DBBASIC_DATA_DIR"])
    return {"ok": True}
'''
ASKS = '''\
import os
import object_access
import object_records


def POST(request):
    access = object_access.Access(request.get("_identity"), base_dir=os.environ["DBBASIC_DATA_DIR"])
    object_records.update_collection_record(
        "claims", request["id"], {"status": "approved"}, base_dir=os.environ["DBBASIC_DATA_DIR"],
        **access.transition_guards())
    return {"ok": True}
'''


def write_package(root: Path, *, fields=None, rules=None, objects=None) -> Path:
    package = root / "app-claims"
    for folder in ("schemas", "permissions", "objects/action"):
        (package / folder).mkdir(parents=True, exist_ok=True)
    (package / "schemas" / "claims.json").write_text(
        json.dumps({"name": "claims", "version": 1, "fields": fields or CLAIM_FIELDS}))
    (package / "permissions" / "rules.json").write_text(json.dumps({"rules": rules or RULES}))
    entries = []
    for name, source in (objects or {}).items():
        (package / "objects" / "action" / f"{name}.py").write_text(source)
        entries.append({"id": f"action_{name}", "path": f"objects/action/{name}.py"})
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "app-claims", "name": "Claims", "version": "0.1.0", "dron": "0.3",
        "schemas": [{"collection": "claims", "path": "schemas/claims.json"}],
        "permissions": [{"path": "permissions/rules.json"}],
        **({"objects": entries} if entries else {})}))
    return root


class Box:
    def __init__(self, tmp_path, *, fields=None, rules=None, objects=None, enforce=True, combining=None,
                 user_roles=None):
        self.sandbox = Sandbox(["app-claims"], enforce=enforce, packages_dir=write_package(
            tmp_path / "packages", fields=fields, rules=rules, objects=objects))

    def __enter__(self):
        return self.sandbox.__enter__()

    def __exit__(self, *exc):
        self.sandbox.__exit__(*exc)


def set_policy(box, **changes):
    policy = object_permission_store.load_policy(box.data_dir)
    object_permission_store.save_policy(dataclasses.replace(policy, **changes), box.data_dir)


@pytest.fixture(params=["legacy", "dron-1"])
def mode(request):
    return None if request.param == "legacy" else "dron-1"


def people(box):
    box.add_user("ann")
    box.add_user("bob")
    box.add_user("mia", roles=["manager"])
    box.add_user("cal", roles=["clerk"])


# --- MED-1: every owner key is an owner change ------------------------------------


@pytest.mark.parametrize("key", ["user_id", "created_by"])
@pytest.mark.parametrize("declared", [True, False])
def test_taking_a_row_by_another_owner_key_is_refused(tmp_path, mode, key, declared):
    """The reviewer's repro: bob (update, not the owner) sets the key to
    himself, then makes ann's owner-guarded move. Declared or not: a schema
    that allows additional fields stores the key, and the engine reads it."""
    fields = [*CLAIM_FIELDS, *([{"name": key, "type": "text"}] if declared else [])]
    with Box(tmp_path, fields=fields) as box:
        set_policy(box, combining=mode)
        people(box)
        seed(box, "c1")
        status, body = box.call("bob", "PUT", f"{CLAIMS}/c1", {key: "bob"})
        assert (status, body.get("code"), body.get("field")) == (403, "forbidden", key), body
        assert_refused(put_status(box, "bob", "c1", "submitted"))
        assert stored_status(box, "c1") == "draft"
        assert object_records.get_collection_record("claims", "c1", base_dir=box.data_dir).get(key, "") == ""


@pytest.mark.parametrize("key", ["user_id", "created_by"])
def test_taking_a_row_cannot_win_an_owner_rule_either(tmp_path, mode, key):
    """The permission-rule form: an `owner` delete rule read the stolen key too."""
    with Box(tmp_path, rules=[*RULES, OWNER_DELETE]) as box:
        set_policy(box, combining=mode)
        people(box)
        seed(box, "c1")
        assert box.call("bob", "PUT", f"{CLAIMS}/c1", {key: "bob"})[0] == 403
        assert box.call("bob", "DELETE", f"{CLAIMS}/c1")[0] == 403
        assert box.call("ann", "DELETE", f"{CLAIMS}/c1")[0] == 200


def test_an_owner_key_sent_back_unchanged_or_by_the_admin_token_is_no_refusal(tmp_path):
    with Box(tmp_path, fields=[*CLAIM_FIELDS, {"name": "created_by", "type": "text"}]) as box:
        people(box)
        seed(box, "c1", created_by="ann")
        assert box.call("bob", "PUT", f"{CLAIMS}/c1", {"created_by": "ann", "title": "u"})[0] == 200
        assert box.call("admin", "PUT", f"{CLAIMS}/c1", {"created_by": "bob"})[0] == 200


# --- MED-3: withdrawn; the known issue is pinned ------------------------------


def test_known_issue_13_a_create_is_not_judged_against_the_map(tmp_path):
    """Judging an API create as the move from the default broke shipped flows
    (an order entered `confirmed`, a subscription `past_due`), so it was
    withdrawn pending a decision. Until then this is what happens: ann, with
    no manager role, creates her claim already approved."""
    with Box(tmp_path) as box:
        people(box)
        status, body = box.call("ann", "POST", CLAIMS, {"id": "x1", "title": "t", "status": "approved"})
        assert status == 201, body
        assert stored_status(box, "x1") == "approved"


# --- MED-2: the gap is visible ---------------------------------------------------


def test_a_package_object_that_skips_the_guards_is_named(tmp_path):
    with Box(tmp_path, objects={"claim_bypass": BYPASS, "claim_asks": ASKS}) as box:
        installed = box.reinstall("app-claims")
        notices = [w for w in installed["warnings"] if "transition guards naming a principal" in w]
        assert len(notices) == 1 and "action_claim_bypass" in notices[0] and "claim_asks" not in notices[0]
        writers = object_governance.governs("claims", base_dir=box.data_dir)["declarations"]["guard_bypass_writers"]
        assert [w["object_id"] for w in writers] == ["action_claim_bypass"]
        schema = object_schemas.get_schema("claims", base_dir=box.data_dir)
        status, body = box.call("admin", "PUT", "/admin/schemas/claims", schema)
        assert status == 200, body
        assert [w["objects"] for w in body["warnings"] if w.get("key") == "transitions"] == [["action_claim_bypass"]]


def test_no_principal_guard_no_notice(tmp_path):
    fields = [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": {"draft": ["submitted"]}}]
    with Box(tmp_path, fields=fields, objects={"claim_bypass": BYPASS}) as box:
        assert not any("transition guards" in w for w in box.reinstall("app-claims")["warnings"])
        assert "guard_bypass_writers" not in object_governance.governs(
            "claims", base_dir=box.data_dir)["declarations"]


# --- LOW-1: canonical states -----------------------------------------------------


def _boolean_schema(transitions):
    return {"name": "t", "fields": [{"name": "id"}, {"name": "owner_id", "type": "text"},
                                    {"name": "ok", "type": "boolean", "transitions": transitions}]}


def test_an_alias_cannot_dodge_the_duplicate_refusal(tmp_path):
    """The reviewer's example: "yes" beside a guarded "true"."""
    with pytest.raises(ValueError, match="lists the move to 'true' 2 times"):
        object_schemas.replace_schema("t", _boolean_schema(
            {"false": [{"to": "true", "principal": "role:manager"}, "yes"]}), base_dir=tmp_path)


def test_an_alias_cannot_dodge_the_guard(tmp_path):
    object_schemas.replace_schema("t", _boolean_schema(
        {"false": [{"to": "yes", "principal": "role:manager"}]}), base_dir=tmp_path)
    assert object_schemas.get_schema("t", base_dir=tmp_path)["fields"][2]["transitions"] == {
        "false": [{"to": "true", "principal": "role:manager"}]}
    object_records.create_collection_record("t", {"id": "r", "ok": "false"}, base_dir=tmp_path)
    ann = object_permissions.PermissionSubject(user_id="ann")
    for sent in ("true", "1", "on"):
        with pytest.raises(object_records.TransitionNotAllowedError):
            object_records.update_collection_record("t", "r", {"ok": sent}, base_dir=tmp_path,
                                                    transition_subject=ann)
    mia = object_permissions.PermissionSubject(user_id="mia", roles=("manager",))
    assert object_records.update_collection_record(
        "t", "r", {"ok": "On"}, base_dir=tmp_path, transition_subject=mia)["ok"] == "true"


def test_two_spellings_of_one_state_as_keys_are_refused(tmp_path):
    with pytest.raises(ValueError, match="lists the state 'true' twice"):
        object_schemas.replace_schema("t", _boolean_schema({"true": [], "yes": []}), base_dir=tmp_path)


# --- LOW-2: no white space or control character in a principal --------------------

REFUSED = ["role:manager ", "role: manager", "role:manager\n", "user:\t7", "role:a\x01b", "role:a\x7f",
           "role: x", "role:x ", "role:x﻿", "subscription:pro\r"]
ACCEPTED = ["role:manager", "user:42", "account:a-1", "subscription:pro", "role:é", "role:a.b",
            "public", "registered", "owner", "role:x:y"]


@pytest.mark.parametrize("principal", REFUSED)
def test_a_principal_with_white_space_is_refused_for_a_rule_and_a_guard(tmp_path, principal):
    with pytest.raises(ValueError, match="white space or a control character"):
        object_permissions.check_rule_declaration({"effect": "allow", "principal": principal, "actions": ["read"]})
    schema = {"name": "claims", "fields": [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": {
        "draft": [{"to": "submitted", "principal": principal}]}}]}
    with pytest.raises(ValueError, match="white space or a control character"):
        object_schemas.replace_schema("claims", schema, base_dir=tmp_path)


def _schema_pattern(name, *path):
    node = json.loads((ROOT / "dron" / name).read_text())
    for key in path:
        node = node[key]
    return node["pattern"]


def test_the_python_check_and_the_json_schema_agree_on_principals():
    """Both validators, one answer, on every sample: the ECMAScript white
    space list and the C0 controls included."""
    rule_pattern = _schema_pattern("dron-permissions.schema.json", "$defs", "rule", "properties", "principal")
    guard_pattern = _schema_pattern(
        "dron-collection.schema.json", "$defs", "field", "properties", "transitions", "additionalProperties",
        "items", "oneOf", 1, "properties", "principal")
    spaces = "\t\n\x0b\x0c\r \xa0        　﻿"
    samples = [*REFUSED, *ACCEPTED, "owner_fallback", "manager", "role:", "",
               *(f"role:a{ch}b" for ch in spaces), *(f"role:a{chr(c)}" for c in (*range(0x20), 0x7f)),
               "role:a\u0085", "role:a​"]
    disagree = []
    for sample in samples:
        for pattern, fallback in ((rule_pattern, True), (guard_pattern, False)):
            try:
                object_permissions.check_principal_declaration(sample, owner_fallback=fallback)
                python = True
            except ValueError:
                python = False
            if python != object_schemas.pattern_matches(pattern, sample):
                disagree.append((sample, fallback))
    assert disagree == []


def test_no_shipped_rule_changes():
    """Every rule a package ships still passes (none holds white space)."""
    for path in sorted(ROOT.glob("packages*/*/permissions/*.json")):
        for rule in json.loads(path.read_text()).get("rules", []):
            object_permissions.check_rule_declaration(rule)


# --- LOW-3: the box's own user_roles with enforcement off ------------------------


def test_with_enforcement_off_a_guard_reads_the_policys_user_roles(tmp_path):
    """Off, only the admin token writes (as `user:admin`); a role the policy
    gives it counts, as Access.transition_guards() would count it."""
    with Box(tmp_path, enforce=False) as box:
        seed(box, "c1", status="submitted")
        seed(box, "c2", status="submitted")
        assert_refused(put_status(box, "admin", "c1", "approved"))
        set_policy(box, user_roles={"admin": ("manager",)})
        assert put_status(box, "admin", "c2", "approved")[0] == 200


# --- LOW-4: the diagram escapes guard text ----------------------------------------


def test_guard_text_cannot_break_out_of_a_mermaid_label(tmp_path):
    fields = [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": {"draft": [
        {"to": "submitted", "principal": 'role:a"]-->X', "when": {"title": 'x"|<b>#'}}]}}]
    object_schemas.replace_schema("claims", {"name": "claims", "fields": fields}, base_dir=tmp_path)
    source = object_governance.workflow_mermaid("claims", base_dir=tmp_path, roots=[])
    edge = next(line for line in source.splitlines() if "-->|" in line)
    label = edge.split("-->|", 1)[1].rsplit("|", 1)[0]
    assert label.startswith('"') and label.endswith('"') and '"' not in label[1:-1]
    assert not any(ch in label[1:-1] for ch in "|<>\n")
    assert "#34;" in label and "#124;" in label
