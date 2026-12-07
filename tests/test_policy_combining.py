"""The policy's `combining` switch (DRON decision A1).

A policy says how its rules combine: `"combining": "legacy" | "dron-1"`.
Absent means legacy, so no box changes on upgrade; an operator switches
deliberately. `legacy` is the engine as it was. `dron-1` was refused at
save and unreadable on disk until all of it was built (A3, A4 and A5, no
implicit owner fallback); it now saves, once the operator confirms the
report of what the switch changes, and a stored file that says it loads.
A mode this server does not know is still refused at save and makes a
stored file unreadable (503), never decided as another mode. The A5 side
(what owners lose, the report) is tests/test_dron_owner_fallback.py.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import object_packages
import object_permission_status
import object_permission_store
import object_permissions
import object_policy_diff
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dron_loader_refusals import _write_package  # noqa: E402

from scripts.try_package import Sandbox  # noqa: E402

OWN = {"effect": "allow", "principal": "registered", "actions": ["read"],
       "collection": "notes", "row_filter": {"owner_id": "$user_id"}, "reason": "own notes"}


def _policy(**extra):
    return {"access_mode": "role_based", "rules": [OWN], **extra}


# --- the model and the file --------------------------------------------------------

def test_a_policy_without_the_key_is_legacy_and_saves_without_it(tmp_path):
    policy = object_permissions.policy_from_dict(_policy())
    assert policy.combining is None
    assert object_permissions.combining_mode(policy) == "legacy"
    assert "combining" not in object_permissions.policy_to_dict(policy)
    object_permission_store.replace_policy(_policy(), tmp_path)
    stored = json.loads(object_permission_store.policy_path(tmp_path).read_text())
    assert "combining" not in stored, "a file that never had the key must not gain it"


def test_an_explicit_legacy_round_trips_through_the_file_and_the_store(tmp_path):
    object_permission_store.replace_policy(_policy(combining="legacy"), tmp_path)
    stored = json.loads(object_permission_store.policy_path(tmp_path).read_text())
    assert stored["combining"] == "legacy"
    loaded = object_permission_store.load_policy(tmp_path)
    assert loaded.combining == "legacy"
    assert object_permissions.policy_to_dict(loaded)["combining"] == "legacy"


def test_legacy_decides_exactly_as_no_key():
    subject = PermissionSubject(user_id="ann")
    for record in (None, {"id": "1", "owner_id": "ann"}, {"id": "2", "owner_id": "bob"}, {}):
        for action in ("read", "update", "delete"):
            without = object_permissions.check_permission(
                subject, action, policy=object_permissions.policy_from_dict(_policy()),
                collection="notes", record=record)
            legacy = object_permissions.check_permission(
                subject, action, policy=object_permissions.policy_from_dict(_policy(combining="legacy")),
                collection="notes", record=record)
            assert legacy == without


# --- save validation ---------------------------------------------------------------

def test_saving_dron_1_is_held_until_the_operator_confirms_the_report_then_saved():
    """A1: "the operator confirms a report before switching". The first PUT
    is the preview: 409, the report and its hash, nothing written. The PUT
    that sends the hash back saves. Switching back is confirmed the same way."""
    with Sandbox([]) as box:
        before = box.call("admin", "GET", "/permissions/policy")[1]["policy"]
        status, body = box.call("admin", "PUT", "/permissions/policy", {"policy": _policy(combining="dron-1")})
        assert (status, body["code"]) == (409, "combining_switch_unconfirmed"), body
        report, digest = body["combining_report"], body["combining_report_hash"]
        assert (report["from"], report["to"], report["owner_fallback"]) == ("legacy", "dron-1", "removed")
        assert box.call("admin", "GET", "/permissions/policy")[1]["policy"] == before, "nothing was saved"
        wrong = box.call("admin", "PUT", "/permissions/policy",
                         {"policy": _policy(combining="dron-1"), "confirm_combining": "sha256:0"})
        assert wrong[0] == 409 and "not confirmed" in wrong[1]["error"]
        status, body = box.call("admin", "PUT", "/permissions/policy",
                                {"policy": _policy(combining="dron-1"), "confirm_combining": digest})
        assert status == 200, body
        assert body["policy"]["combining"] == "dron-1"
        assert box.call("admin", "GET", "/permissions/status")[1]["policy"]["combining"] == "dron-1"
        # Saving again in the same mode asks nothing.
        assert box.call("admin", "PUT", "/permissions/policy", {"policy": _policy(combining="dron-1")})[0] == 200
        status, body = box.call("admin", "PUT", "/permissions/policy", {"policy": _policy()})
        assert status == 409 and body["combining_report"]["owner_fallback"] == "restored"
        assert box.call("admin", "PUT", "/permissions/policy", {
            "policy": _policy(), "confirm_combining": body["combining_report_hash"]})[0] == 200


@pytest.mark.parametrize("value", ["Legacy", "dron-2", "dron1", "", None, 1, True, ["legacy"], ["dron-1"]])
def test_any_other_value_is_refused_naming_the_key(tmp_path, value):
    with pytest.raises(object_permissions.PolicyDeclarationError) as refused:
        object_permission_store.replace_policy(_policy(combining=value), tmp_path)
    assert [problem["key"] for problem in refused.value.problems] == ["combining"]
    assert not object_permission_store.policy_path(tmp_path).exists()


def test_a_misspelt_value_gets_a_did_you_mean(tmp_path):
    with pytest.raises(object_permissions.PolicyDeclarationError, match="did you mean 'legacy'"):
        object_permission_store.replace_policy(_policy(combining="legasy"), tmp_path)


# --- reading a file that says dron-1 -----------------------------------------------

def test_a_stored_dron_1_policy_loads_and_is_decided_as_dron_1(tmp_path):
    """A hand edit, or a backup from a box that switched: read as written."""
    path = object_permission_store.policy_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_policy(combining="dron-1")))
    assert object_permission_store.load_policy(tmp_path).combining == "dron-1"
    status = object_permission_status.policy_status(base_dir=tmp_path)
    assert status["valid"] is True and status["combining"] == "dron-1"
    with Sandbox([]) as box:
        box.add_user("ann")
        path = object_permission_store.policy_path(box.data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_policy(combining="dron-1")))
        status, body = box.call("ann", "GET", "/collections/notes/records")
        assert status == 200, body


def test_a_stored_unknown_mode_is_unreadable_so_requests_fail_closed(tmp_path):
    path = object_permission_store.policy_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_policy(combining="dron-2")))
    with pytest.raises(ValueError, match="must be one of"):
        object_permission_store.load_policy(tmp_path)


def test_a_policy_built_in_code_with_dron_1_is_decided_as_dron_1_and_an_unknown_mode_raises():
    rule = PermissionRule.allow("registered", ["read"], collection="notes")
    policy = PermissionPolicy(rules=(rule,), combining="dron-1")
    evaluation = object_permissions.evaluate_permission(PermissionSubject(user_id="ann"), "read",
                                                        policy=policy, collection="notes")
    assert evaluation.decision.allowed and evaluation.trace.combining == "dron-1"
    with pytest.raises(ValueError, match="must be one of"):
        object_permissions.check_permission(PermissionSubject(user_id="ann"), "read",
                                            policy=PermissionPolicy(rules=(rule,), combining="dron-2"),
                                            collection="notes")


# --- where the mode is reported ----------------------------------------------------

def test_the_status_endpoint_and_the_trace_report_the_mode(tmp_path):
    with Sandbox([]) as box:
        status, body = box.call("admin", "GET", "/permissions/status")
        assert status == 200
        assert body["policy"]["combining"] == "legacy"
        assert box.call("admin", "PUT", "/permissions/policy", {"policy": _policy(combining="legacy")})[0] == 200
        assert box.call("admin", "GET", "/permissions/status")[1]["policy"]["combining"] == "legacy"
    evaluation = object_permissions.evaluate_permission(
        PermissionSubject(user_id="ann"), "read", policy=object_permissions.policy_from_dict(_policy()),
        collection="notes")
    assert evaluation.trace.combining == "legacy"
    assert object_permissions.trace_to_dict(evaluation.trace)["combining"] == "legacy"


# --- a package install keeps the key -----------------------------------------------

def test_a_package_install_and_upgrade_keep_the_operators_combining_key(tmp_path):
    """The installer rebuilt the policy field by field; a field it did not
    copy would be dropped on every install, switching a box back."""
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    object_permission_store.replace_policy(_policy(combining="legacy"), data)
    _write_package(packages)
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    assert json.loads(object_permission_store.policy_path(data).read_text())["combining"] == "legacy"
    # An upgrade that withdraws the package's rule (the retraction save).
    (packages / "widgets" / "permissions" / "rules.json").write_text(json.dumps({"rules": []}))
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects],
                                    allow_replace=True)
    stored = json.loads(object_permission_store.policy_path(data).read_text())
    assert stored["combining"] == "legacy"
    assert not [rule for rule in stored["rules"] if rule.get("package") == "widgets"]


# --- the policy diff ---------------------------------------------------------------

def _as_dict(payload):
    return object_permissions.policy_to_dict(object_permissions.policy_from_dict(payload))


@pytest.mark.parametrize("before, after", [("legacy", "dron-1"), ("dron-1", "legacy"), (None, "dron-1")])
def test_any_change_of_combining_is_a_loosening_that_needs_confirmation(before, after):
    current = {**_as_dict(_policy()), **({"combining": before} if before else {})}
    snapshot = {**_as_dict(_policy()), "combining": after}
    diff = object_policy_diff.compute_policy_diff(current, snapshot)
    assert diff["loosens"] is True
    assert [(c["kind"], c["effect"]) for c in diff["changes"]] == [("combining", "loosens")]
    assert "rule combining" in object_policy_diff.format_policy_diff(diff)


def test_an_absent_key_and_an_explicit_legacy_are_no_change():
    diff = object_policy_diff.compute_policy_diff(_as_dict(_policy()), _as_dict(_policy(combining="legacy")))
    assert diff["changed"] is False
