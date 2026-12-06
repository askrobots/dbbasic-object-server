"""The policy's `combining` switch (DRON decision A1, AskRobots 7ff96d81).

A policy says how its rules combine: `"combining": "legacy" | "dron-1"`.
Absent means legacy, so no box changes on upgrade; an operator switches
deliberately. This step builds the switch only. `legacy` is the engine as it
was. `dron-1` is not built, so it is refused at save with a message saying
so, and a stored file that says it is unreadable (fail closed, 503) rather
than decided as legacy: a switch that silently did nothing would tell the
operator they had switched, and dron-1 takes the owner fallback away, so
deciding it as legacy would grant owners what the operator meant to remove.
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

def test_saving_dron_1_is_refused_with_a_400_naming_the_key_and_saying_it_is_not_built():
    """A switch that saved and changed nothing would mislead: refused."""
    with Sandbox([]) as box:
        before = box.call("admin", "GET", "/permissions/policy")[1]["policy"]
        status, body = box.call("admin", "PUT", "/permissions/policy", {"policy": _policy(combining="dron-1")})
        assert status == 400
        assert [(p["index"], p["key"]) for p in body["problems"]] == [(None, "combining")]
        assert "not available on this server yet" in body["error"]
        assert box.call("admin", "GET", "/permissions/policy")[1]["policy"] == before, "nothing was saved"


@pytest.mark.parametrize("value", ["Legacy", "dron-2", "dron1", "", None, 1, True, ["legacy"]])
def test_any_other_value_is_refused_naming_the_key(tmp_path, value):
    with pytest.raises(object_permissions.PolicyDeclarationError) as refused:
        object_permission_store.replace_policy(_policy(combining=value), tmp_path)
    assert [problem["key"] for problem in refused.value.problems] == ["combining"]
    assert not object_permission_store.policy_path(tmp_path).exists()


def test_a_misspelt_value_gets_a_did_you_mean(tmp_path):
    with pytest.raises(object_permissions.PolicyDeclarationError, match="did you mean 'legacy'"):
        object_permission_store.replace_policy(_policy(combining="legasy"), tmp_path)


# --- reading a file that says dron-1 -----------------------------------------------

def test_a_stored_dron_1_policy_is_unreadable_so_requests_fail_closed(tmp_path):
    """Not decided as legacy: a box whose file says dron-1 (a hand edit, a
    backup from a later server) serves 503 to non-admin requests, as for any
    policy it cannot read."""
    path = object_permission_store.policy_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_policy(combining="dron-1")))
    with pytest.raises(ValueError, match="not available on this server yet"):
        object_permission_store.load_policy(tmp_path)
    status = object_permission_status.policy_status(base_dir=tmp_path)
    assert status["valid"] is False and status["combining"] is None
    with Sandbox([]) as box:
        box.add_user("ann")
        path = object_permission_store.policy_path(box.data_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_policy(combining="dron-1")))
        status, body = box.call("ann", "GET", "/collections/notes/records")
        assert (status, body["code"]) == (503, "permission_policy_unavailable")


def test_a_policy_built_in_code_with_dron_1_is_not_decided_as_legacy():
    policy = PermissionPolicy(rules=(PermissionRule.allow("registered", ["read"], collection="notes"),),
                              combining="dron-1")
    with pytest.raises(ValueError, match="not available on this server yet"):
        object_permissions.check_permission(PermissionSubject(user_id="ann"), "read",
                                            policy=policy, collection="notes")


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
