"""DRON A6: a transition guard may name a principal, ANDed with its `when`.

The owner's decision (note 5eb70adc, article 7ff96d81 "A6"): a guarded move
`{"to": ..., "when": {...}}` may also say WHO may make it, in the permission
rules' own principal grammar (role:<name>, registered, owner, user:<id>,
account:<id>, subscription:<plan>, public). The move is allowed only when the
principal matches the caller AND every `when` pair holds on the stored row. A
guard without a principal is exactly what it was.

What is pinned here, with why each matters:

  * the three outcomes (match + when = allowed, principal miss = 403, when
    false = 403) over the record API, under both combining modes: a guard
    that silently let a non-manager approve is the whole failure A6 exists
    to prevent;
  * the principal reads policy-assigned roles (the HTTP path hands the
    policy down), or a manager named only in policy.json is refused;
  * `owner` is the STORED row's owner keys, with no fallback; an admin role
    is not a bypass; anonymous callers meet only `public`;
  * every writer: PUT (and MCP, which is the same PUT), a package object
    through object_access, a trusted storage writer, the import CLI's bulk
    update, and replication apply, which must not judge at all;
  * strict loading: an unknown principal is refused at save and install,
    a move listed twice when one entry names a principal is refused (how
    several guards combine is not decided), and a package using a guard
    principal must declare "dron": "0.3".
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

import object_access
import object_import
import object_packages
import object_permission_store
import object_permissions
import object_records
import object_replication_journal
import object_schemas
from scripts.try_package import Sandbox

CLAIMS = "/collections/claims/records"

STATUS = {
    "name": "status", "type": "enum", "default": "draft",
    "enum": ["draft", "submitted", "approved", "rejected", "paid", "closed"],
    "transitions": {
        "draft": [{"to": "submitted", "principal": "owner"}],
        "submitted": [{"to": "approved", "principal": "role:manager", "when": {"lvl": "low"}},
                      {"to": "rejected", "principal": "registered"}],
        "approved": [{"to": "paid", "principal": "public"}, "closed"],
        "rejected": [{"to": "closed", "when": {"owner_id": "$user_id"}}],
        "paid": [],
        "closed": [],
    },
}
CLAIM_FIELDS = [
    {"name": "id"},
    {"name": "title", "type": "text"},
    {"name": "owner_id", "type": "text"},
    {"name": "lvl", "type": "text", "default": "low"},
    STATUS,
]
# Permissions are wide on purpose: every refusal below is the guard's, never
# the rules'. (A public update rule is not something to ship; it isolates
# the guard for the anonymous case.)
RULES = [{"effect": "allow", "principal": "public", "actions": ["create", "read", "update"],
          "collection": "claims", "reason": "the guard decides moves in this test"}]


def write_package(root: Path, *, fields=None, manifest_extra=None) -> Path:
    package = root / "app-claims"
    for folder in ("schemas", "permissions"):
        (package / folder).mkdir(parents=True, exist_ok=True)
    schema = {"name": "claims", "version": 1, "fields": fields or CLAIM_FIELDS}
    (package / "schemas" / "claims.json").write_text(json.dumps(schema))
    (package / "permissions" / "rules.json").write_text(json.dumps({"rules": RULES}))
    manifest = {"id": "app-claims", "name": "Claims", "version": "0.1.0",
                "schemas": [{"collection": "claims", "path": "schemas/claims.json"}],
                "permissions": [{"path": "permissions/rules.json"}],
                **({"dron": "0.3"} if manifest_extra is None else manifest_extra)}
    (package / "dbbasic-package.json").write_text(json.dumps(manifest))
    return root


def sandbox(tmp_path, *, combining=None, user_roles=None) -> Sandbox:
    box = Sandbox(["app-claims"], packages_dir=write_package(tmp_path / "packages"))
    box.__enter__()
    if combining is not None or user_roles is not None:
        policy = object_permission_store.load_policy(box.data_dir)
        policy = dataclasses.replace(
            policy,
            combining=combining if combining is not None else policy.combining,
            user_roles={**policy.user_roles, **(user_roles or {})})
        object_permission_store.save_policy(policy, box.data_dir)
    return box


@pytest.fixture(params=["legacy", "dron-1"])
def box(request, tmp_path):
    """The toy package under each combining mode: a guard is judged the same
    under both (it is not a rule, so neither combining reading touches it)."""
    combining = None if request.param == "legacy" else "dron-1"
    sandbox_box = sandbox(tmp_path, combining=combining)
    sandbox_box.add_user("ann")
    sandbox_box.add_user("bob")
    sandbox_box.add_user("mia", roles=["manager"])
    sandbox_box.add_user("root", roles=["admin"])
    try:
        yield sandbox_box
    finally:
        sandbox_box.__exit__(None, None, None)


def seed(box, record_id, **values):
    row = {"id": record_id, "title": "t", "owner_id": "ann", "lvl": "low", "status": "draft", **values}
    object_records.create_collection_record("claims", row, base_dir=box.data_dir)


def put_status(box, user, record_id, status):
    return box.call(user, "PUT", f"{CLAIMS}/{record_id}", {"status": status})


def stored_status(box, record_id):
    return object_records.get_collection_record("claims", record_id, base_dir=box.data_dir)["status"]


def assert_refused(answer):
    status, body = answer
    assert (status, body.get("code")) == (403, "forbidden"), answer
    assert "for this subject" in body["error"]


# --- the three outcomes ----------------------------------------------------------


def test_a_principal_that_matches_with_a_when_that_holds_is_allowed(box):
    """role:manager AND lvl=low: the manager moves a low claim."""
    seed(box, "c1", status="submitted")
    status, body = put_status(box, "mia", "c1", "approved")
    assert status == 200, body
    assert stored_status(box, "c1") == "approved"


def test_a_principal_that_misses_refuses_even_when_the_when_holds(box):
    """Without A6 the guard is {"lvl": "low"} alone and ann (no role) would
    approve her own claim: the failure this decision exists to prevent."""
    seed(box, "c1", status="submitted")
    assert_refused(put_status(box, "ann", "c1", "approved"))
    assert stored_status(box, "c1") == "submitted"


def test_a_when_that_fails_refuses_even_when_the_principal_matches(box):
    """ANDed, not ORed: the manager may not approve a high claim."""
    seed(box, "c1", status="submitted", lvl="high")
    assert_refused(put_status(box, "mia", "c1", "approved"))
    assert stored_status(box, "c1") == "submitted"


def test_a_role_assigned_in_the_policy_counts(tmp_path):
    """The policy's user_roles are a place roles live (Sandbox.add_user's
    docstring). The record API hands its policy down with the subject; were it
    not, a manager named only in policy.json would be refused here."""
    box = sandbox(tmp_path, user_roles={"pat": ("manager",)})
    try:
        box.add_user("pat")
        seed(box, "c1", status="submitted")
        status, body = put_status(box, "pat", "c1", "approved")
        assert status == 200, body
    finally:
        box.__exit__(None, None, None)


def test_a_guard_without_a_principal_is_what_it_was(box):
    """rejected -> closed is a when-only guard: the owner may, others may not."""
    seed(box, "c1", status="rejected")
    seed(box, "c2", status="rejected")
    assert_refused(put_status(box, "bob", "c1", "closed"))
    assert put_status(box, "ann", "c2", "closed")[0] == 200


# --- owner, admins, anonymous ----------------------------------------------------


def test_owner_is_the_stored_rows_owner_and_nobody_else(box):
    """`owner` names the row's owner keys, as a rule's does, and nothing more:
    no fallback, under either mode."""
    seed(box, "c1")
    seed(box, "c2", owner_id="", status="draft")
    assert_refused(put_status(box, "bob", "c1", "submitted"))
    assert_refused(put_status(box, "mia", "c1", "submitted"))
    # A row with no owner has no owner to match.
    assert_refused(put_status(box, "ann", "c2", "submitted"))
    assert put_status(box, "ann", "c1", "submitted")[0] == 200


def test_owner_is_judged_on_the_stored_row_not_the_written_one(tmp_path):
    """A write that also names a new owner does not make its writer the owner
    for the guard: the guard reads the row as stored, like `when` does."""
    data = tmp_path / "data"
    object_schemas.replace_schema("claims", {"name": "claims", "fields": CLAIM_FIELDS}, base_dir=data)
    object_records.create_collection_record(
        "claims", {"id": "c1", "owner_id": "ann", "status": "draft"}, base_dir=data)
    bob = object_permissions.PermissionSubject(user_id="bob")
    with pytest.raises(object_records.TransitionNotAllowedError):
        object_records.update_collection_record(
            "claims", "c1", {"status": "submitted", "owner_id": "bob"}, base_dir=data,
            transition_subject=bob, transition_policy=object_permissions.PermissionPolicy())


def test_owner_reads_every_owner_key(tmp_path):
    """owner_id, user_id and created_by, as for a rule (OWNER_KEYS)."""
    data = tmp_path / "data"
    fields = [*CLAIM_FIELDS, {"name": "user_id", "type": "text"}, {"name": "created_by", "type": "text"}]
    object_schemas.replace_schema("claims", {"name": "claims", "fields": fields}, base_dir=data)
    for record_id, key in (("u", "user_id"), ("c", "created_by")):
        object_records.create_collection_record(
            "claims", {"id": record_id, "owner_id": "", key: "bob", "status": "draft"}, base_dir=data)
        stored = object_records.update_collection_record(
            "claims", record_id, {"status": "submitted"}, base_dir=data,
            transition_subject=object_permissions.PermissionSubject(user_id="bob"))
        assert stored["status"] == "submitted"


def test_an_admin_role_is_held_to_a_guard_like_anyone(box):
    """A guard is not a grant. Today the admin token is held to `when`
    (S27); it is held to a principal the same way, and an admin role matches
    only a guard naming that role."""
    seed(box, "c1", status="submitted")
    assert_refused(put_status(box, "admin", "c1", "approved"))
    assert_refused(put_status(box, "root", "c1", "approved"))
    assert put_status(box, "mia", "c1", "approved")[0] == 200


def test_an_anonymous_caller_meets_only_public_guards(box):
    seed(box, "c1", status="approved")
    seed(box, "c2", status="submitted")
    seed(box, "c3", status="draft")
    assert put_status(box, None, "c1", "paid")[0] == 200
    assert_refused(put_status(box, None, "c2", "rejected"))   # registered
    assert_refused(put_status(box, None, "c3", "submitted"))  # owner


def test_registered_matches_any_signed_in_caller(box):
    seed(box, "c1", status="submitted")
    assert put_status(box, "bob", "c1", "rejected")[0] == 200


def test_an_unlisted_move_is_still_400_not_403(box):
    seed(box, "c1", status="submitted")
    status, body = put_status(box, "mia", "c1", "paid")
    assert status == 400 and "allowed: approved, rejected" in body["error"]


# --- every writer ---------------------------------------------------------------


def test_mcp_update_record_meets_the_same_guard(box):
    """The MCP bridge's update_record becomes a PUT of the record route
    (object_mcp.tool_route); sent as the caller, it meets the same guard."""
    import object_mcp
    seed(box, "c1", status="submitted")
    method, path, _query, body = object_mcp.tool_route("update_record", {
        "collection": "claims", "record_id": "c1", "changes": {"status": "approved"}})
    assert_refused(box.call("ann", method, path, json.loads(body)))
    assert box.call("mia", method, path, json.loads(body))[0] == 200


def test_a_package_object_that_passes_access_guards_is_judged_for_its_person(tmp_path):
    """object_access.Access.transition_guards(): what a package object passes
    to have a move judged for the person it acts for."""
    box = sandbox(tmp_path, user_roles={"pat": ("manager",)})
    try:
        for record_id in ("c1", "c2", "c3"):
            seed(box, record_id, status="submitted")
        ann = object_access.Access({"user_id": "ann"}, base_dir=box.data_dir)
        with pytest.raises(object_records.TransitionNotAllowedError):
            object_records.update_collection_record(
                "claims", "c1", {"status": "approved"}, base_dir=box.data_dir, **ann.transition_guards())
        # Policy-assigned roles count here too: Access hands its policy down.
        pat = object_access.Access({"user_id": "pat"}, base_dir=box.data_dir)
        object_records.update_collection_record(
            "claims", "c2", {"status": "approved"}, base_dir=box.data_dir, **pat.transition_guards())
        # No identity is anonymous, as everywhere in Access: a registered guard refuses it.
        nobody = object_access.Access(None, base_dir=box.data_dir)
        with pytest.raises(object_records.TransitionNotAllowedError):
            object_records.update_collection_record(
                "claims", "c3", {"status": "rejected"}, base_dir=box.data_dir, **nobody.transition_guards())
        assert [stored_status(box, i) for i in ("c1", "c2", "c3")] == ["submitted", "approved", "submitted"]
    finally:
        box.__exit__(None, None, None)


def test_a_storage_writer_with_no_subject_is_trusted(box):
    """The daemon, a package object that passes no guards, a CLI: the map is
    checked, the guard is not -- as for `when` before A6 and as require rules
    are not asked of a storage write without a row_check."""
    seed(box, "c1", status="submitted", lvl="high")
    stored = object_records.update_collection_record(
        "claims", "c1", {"status": "approved"}, base_dir=box.data_dir)
    assert stored["status"] == "approved"
    with pytest.raises(object_records.InvalidRecordPayloadError):
        object_records.update_collection_record("claims", "c1", {"status": "draft"}, base_dir=box.data_dir)


def test_the_import_clis_bulk_update_is_a_trusted_writer(tmp_path):
    """`--update-existing` is the one bulk updater, run by the operator from
    the box's shell: trusted, so a guard is not asked (the map still is)."""
    data = tmp_path / "data"
    object_schemas.replace_schema("claims", {"name": "claims", "fields": CLAIM_FIELDS}, base_dir=data)
    for record_id in ("c1", "c2"):
        object_records.create_collection_record(
            "claims", {"id": record_id, "owner_id": "ann", "status": "submitted"}, base_dir=data)
    (tmp_path / "claims.json").write_text(json.dumps(
        [{"Id": "c1", "Status": "approved"}, {"Id": "c2", "Status": "rejected"}]))
    (tmp_path / "plan.json").write_text(json.dumps({"order": ["claims"], "collections": {
        "claims": {"input": "claims.json", "mapping": {"Id": "id", "Status": "status"}}}}))
    plan = object_import.load_plan(tmp_path / "plan.json")
    object_import.run_import(plan, base_dir=data, roots=[], dry_run=False, actor="op", update_existing=True)
    rows = {row["id"]: row["status"] for row in object_records.read_collection_records("claims", base_dir=data)}
    assert rows == {"c1": "approved", "c2": "rejected"}


def test_replication_apply_does_not_judge_a_guard(tmp_path, monkeypatch):
    """A follower stores what the primary decided: the primary judged the
    move for its caller, and a follower has no caller to judge. Re-judging
    would leave the follower diverged (or, with a role assigned only on the
    primary, refuse what the primary allowed)."""
    data = tmp_path / "data"
    object_schemas.replace_schema("claims", {"name": "claims", "fields": CLAIM_FIELDS}, base_dir=data)
    object_records.create_collection_record(
        "claims", {"id": "c1", "owner_id": "ann", "lvl": "low", "status": "submitted"}, base_dir=data)
    before = object_records.get_collection_record("claims", "c1", base_dir=data)
    after = {**before, "status": "approved"}
    called = []
    for module, name in ((object_records, "_validate_field_transitions"),
                         (object_permissions, "principal_matches")):
        monkeypatch.setattr(module, name, lambda *_a, _n=name, **_k: called.append(_n))
    outcome, _ = object_records.apply_replicated_record(
        "claims", "c1", after=after, fields=list(after), base_dir=data,
        before_rev=object_replication_journal.row_rev(before),
        after_rev=object_replication_journal.row_rev(after))
    assert (outcome, called) == ("applied", [])
    assert object_records.get_collection_record("claims", "c1", base_dir=data)["status"] == "approved"


# --- several guards -------------------------------------------------------------


def _schema_with(transitions):
    return {"name": "claims", "fields": [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": transitions}]}


@pytest.mark.parametrize("entries", [
    ["approved", {"to": "approved", "principal": "role:manager"}],
    [{"to": "approved", "principal": "owner"}, {"to": "approved", "principal": "role:manager"}],
    [{"to": "approved", "when": {"lvl": "low"}}, {"to": "approved", "principal": "role:manager"}],
])
def test_a_move_listed_twice_with_a_principal_is_refused(tmp_path, entries):
    """Whether two guards on one move mean "either" or "both" is not decided;
    "either" would let a plain entry beside a principal undo it. Refusing is
    the reading that grants least and the one that can be relaxed later
    without changing any stored schema's meaning."""
    with pytest.raises(ValueError, match="lists the move to 'approved' 2 times"):
        object_schemas.replace_schema("claims", _schema_with({"submitted": entries}), base_dir=tmp_path)


def test_a_move_listed_twice_without_a_principal_means_what_it_did(tmp_path):
    """Before A6 the first entry that holds allows the move; unchanged."""
    object_schemas.replace_schema("claims", _schema_with(
        {"submitted": ["approved", {"to": "approved", "when": {"owner_id": "$user_id"}}]}), base_dir=tmp_path)
    object_records.create_collection_record(
        "claims", {"id": "c1", "owner_id": "ann", "status": "submitted"}, base_dir=tmp_path)
    stored = object_records.update_collection_record(
        "claims", "c1", {"status": "approved"}, base_dir=tmp_path,
        transition_subject=object_permissions.PermissionSubject(user_id="bob"))
    assert stored["status"] == "approved"


def test_each_move_from_a_state_has_its_own_guard(box):
    """Two moves out of one state, each guarded by a different principal."""
    seed(box, "c1", status="submitted")
    seed(box, "c2", status="submitted")
    assert_refused(put_status(box, "bob", "c1", "approved"))
    assert put_status(box, "bob", "c2", "rejected")[0] == 200
    assert put_status(box, "mia", "c1", "approved")[0] == 200


# --- strict loading -------------------------------------------------------------


@pytest.mark.parametrize("principal,expected", [
    ("manager", "did you mean 'role:manager'"),
    ("role:", "is not public, registered, owner or role:"),
    ("owner_fallback", "deny-only marker"),
    ("Owner", "did you mean 'owner'"),
    (7, "is not public"),
])
def test_an_unknown_principal_is_refused_at_save(tmp_path, principal, expected):
    schema = _schema_with({"submitted": [{"to": "approved", "principal": principal}]})
    with pytest.raises(ValueError, match="move to 'approved'") as raised:
        object_schemas.replace_schema("claims", schema, base_dir=tmp_path)
    assert expected in str(raised.value)
    assert not (tmp_path / "schemas" / "claims.json").exists()


def test_a_rules_principal_message_is_unchanged():
    """The parser is shared, not forked: a rule says what it always said."""
    with pytest.raises(ValueError) as raised:
        object_permissions.check_rule_declaration(
            {"effect": "allow", "principal": "manager", "actions": ["read"]})
    assert str(raised.value) == (
        "principal 'manager' is not public, registered, owner, owner_fallback "
        "or role:/user:/account:/subscription:<name> (did you mean 'role:manager'?)")


def test_an_unknown_principal_in_a_package_is_refused_at_install(tmp_path):
    fields = [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": {"draft": [{"to": "submitted", "principal": "boss"}]}}]
    root = write_package(tmp_path / "packages", fields=fields)
    with pytest.raises(object_packages.PackageInstallError, match="principal 'boss'"):
        object_packages.install_package("app-claims", root=root, base_dir=tmp_path / "data",
                                        object_roots=[tmp_path])
    assert not (tmp_path / "data" / "schemas" / "claims.json").exists()


@pytest.mark.parametrize("manifest_extra", [{}, {"dron": "0.2"}])
def test_a_package_naming_a_guard_principal_must_declare_dron_0_3(tmp_path, manifest_extra):
    root = write_package(tmp_path / "packages", manifest_extra=manifest_extra)
    with pytest.raises(object_packages.PackageInstallError,
                       match=r'names a principal on a transition guard.*"dron": "0.3"'):
        object_packages.install_package("app-claims", root=root, base_dir=tmp_path / "data",
                                        object_roots=[tmp_path])
    plan = object_packages.dry_run_package("app-claims", root=root, base_dir=tmp_path / "data2",
                                           object_roots=[tmp_path])
    assert not plan["safe_to_install"]
    assert any("names a principal on a transition guard" in warning for warning in plan["warnings"])


def test_a_package_with_when_only_guards_needs_no_dron_version(tmp_path):
    fields = [*CLAIM_FIELDS[:-1], {**STATUS, "transitions": {
        "draft": [{"to": "submitted", "when": {"owner_id": "$user_id"}}]}}]
    root = write_package(tmp_path / "packages", fields=fields, manifest_extra={})
    object_packages.install_package("app-claims", root=root, base_dir=tmp_path / "data", object_roots=[tmp_path])


def test_the_governance_diagram_labels_a_guard_with_its_principal(box):
    import object_governance
    source = object_governance.workflow_mermaid("claims", base_dir=box.data_dir)
    assert '|"role:manager, lvl=low"|' in source
    moves = object_governance.governs("claims", base_dir=box.data_dir)["declarations"]["transitions"]["status"]
    assert moves["submitted"][0] == {"to": "approved", "when": {"lvl": "low"}, "principal": "role:manager"}
