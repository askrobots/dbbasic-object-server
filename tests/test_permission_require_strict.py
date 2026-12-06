"""A require is read strictly wherever a loose reading would refuse less.

Two ways a fence could quietly become no fence, both found in review:

- A stored require with a serious mistake (a misspelt or missing row_filter,
  a window the engine cannot read, a principal or an action that is not
  one, an object_id) used to refuse nothing, even with
  DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS on, which marks only allows.
  Now the engine marks such a rule broken when it reads the file
  (object_permissions._mark_broken_requires), always, and reads each broken
  key the strict way: no row meets an unreadable filter, an unreadable
  window is always open, an unreadable principal is everybody, unreadable
  actions are every action, and an object_id is ignored. An admin role is
  decided before any require, so it still passes.
- A condition on a $-variable that resolved to nothing held for `ne`:
  `{"vendor": {"op": "ne", "value": "$account_id"}}` let a user with no
  account through. Now a require condition whose $-variable resolves to
  None, blank or nothing the engine knows holds for no row, whatever the
  operator.
"""

from __future__ import annotations

import json

import pytest

import object_permission_store
import object_permissions as permissions
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject

ZED = PermissionSubject(user_id="zed")
ANN = PermissionSubject(user_id="ann", account_id="acme")
BLANK = PermissionSubject(user_id="bea", account_id="  ")
ROOT = PermissionSubject(user_id="root", roles=("admin",))
CLERK = PermissionSubject(user_id="cy", roles=("clerk",))

ALLOW = {"effect": "allow", "principal": "registered", "actions": ["read", "update"], "collection": "t"}
GOOD = {"effect": "require", "principal": "registered", "actions": ["read"], "collection": "t",
        "row_filter": {"a": "b"}, "reason": "fence"}
ROW = {"id": "1", "a": "x", "vendor": "acme", "owner_id": "zed"}
MEETS = {"id": "2", "a": "b", "vendor": "acme", "owner_id": "zed"}


def _allowed(policy, subject=ZED, record=ROW, action="read", collection="t"):
    return permissions.check_permission(subject, action, policy=policy, collection=collection,
                                        record=record).allowed


def _without(rule, key):
    return {k: v for k, v in rule.items() if k != key}


# (label, the stored require, a subject it must still refuse, a row it must refuse)
BROKEN = [
    ("a misspelt row_filter", {**_without(GOOD, "row_filter"), "row_fitler": {"a": "b"}}, ZED, MEETS),
    ("no row_filter at all", _without(GOOD, "row_filter"), ZED, MEETS),
    ("an empty row_filter", {**GOOD, "row_filter": {}}, ZED, MEETS),
    ("an expiry the engine cannot read", {**GOOD, "expires_at": "next tuesday"}, ZED, ROW),
    ("a start the engine cannot read", {**GOOD, "valid_from": "soon"}, ZED, ROW),
    ("a principal that is not one", {**GOOD, "principal": "admin"}, ZED, ROW),
    ("an action that is not one", {**GOOD, "actions": ["reed"]}, ZED, ROW),
    ("an object_id", {**GOOD, "object_id": "site_t"}, ZED, ROW),
]


@pytest.mark.parametrize("fail_closed", ["", "1"], ids=["setting off", "setting on"])
@pytest.mark.parametrize("label,rule,subject,row", BROKEN, ids=[c[0] for c in BROKEN])
def test_a_stored_require_with_a_serious_mistake_refuses_rather_than_holding_for_nobody(
        tmp_path, monkeypatch, fail_closed, label, rule, subject, row):
    monkeypatch.setenv(permissions.FAIL_CLOSED_WIDENED_ALLOWS_ENV, fail_closed)
    stored = {"access_mode": "role_based", "rules": [ALLOW, rule]}
    (tmp_path / "permissions").mkdir(exist_ok=True)
    object_permission_store.policy_path(tmp_path).write_text(json.dumps(stored))
    policy = object_permission_store.load_policy(tmp_path)
    assert not _allowed(policy, subject, row), f"{label}: the broken fence let the row through"
    assert _allowed(policy, ROOT, row), "an admin role still passes every require"
    assert permissions.policy_to_dict(policy)["rules"][1] == permissions.rule_to_dict(
        permissions.rule_from_dict(rule)), "the file is not rewritten: the mark is the box's reading only"


def test_each_broken_key_is_read_strictly_and_only_that_key():
    policy = permissions.policy_from_dict({"rules": [ALLOW, {**GOOD, "actions": ["reed"]}]})
    assert policy.rules[1].broken == frozenset({"actions"})
    assert not _allowed(policy, action="update"), "unreadable actions: every action"
    assert _allowed(policy, record=MEETS, action="update"), "the filter is still read: a row meeting it passes"
    window = permissions.policy_from_dict({"rules": [ALLOW, {**GOOD, "expires_at": "never"}]})
    assert window.rules[1].broken == frozenset({"expires_at"})
    assert _allowed(window, record=MEETS), "an unreadable window keeps the filter: it is always in force"
    anybody = permissions.policy_from_dict({"rules": [ALLOW, {**GOOD, "principal": "nobody"}]})
    assert not _allowed(anybody, ANN) and _allowed(anybody, ANN, MEETS)
    obj = permissions.policy_from_dict({"rules": [ALLOW, {**GOOD, "object_id": "site_t"}]})
    assert not _allowed(obj) and _allowed(obj, record=MEETS)
    other = permissions.policy_from_dict({"rules": [{**ALLOW, "collection": "u"}, {**GOOD, "object_id": "o"}]})
    assert _allowed(other, collection="u"), "the fence stays on its own collection"


def test_a_good_require_and_a_policy_without_one_are_not_marked():
    policy = permissions.policy_from_dict({"rules": [ALLOW, GOOD]})
    assert [rule.broken for rule in policy.rules] == [frozenset(), frozenset()]
    plain = {"rules": [ALLOW, {**ALLOW, "rowfilter": {"a": "b"}}]}
    assert all(rule.broken == frozenset() for rule in permissions.policy_from_dict(plain).rules), (
        "only a require is read strictly; an allow is the fail-closed setting's business")


def test_the_collection_question_still_waits_for_the_row():
    """A broken require with no readable filter refuses each row, not the
    list itself: the list answers with the rows that pass (none)."""
    policy = permissions.policy_from_dict({"rules": [ALLOW, _without(GOOD, "row_filter")]})
    assert permissions.check_permission(ZED, "read", policy=policy, collection="t").allowed
    assert not _allowed(policy, record=MEETS)


def test_the_trace_names_the_broken_require_as_what_refused():
    policy = permissions.policy_from_dict({"rules": [ALLOW, {**GOOD, "expires_at": "next tuesday"}]})
    trace = permissions.evaluate_permission(ZED, "read", policy=policy, collection="t", record=ROW).trace
    assert (trace.decided_by, trace.rule_id) == ("require", permissions.rule_id(policy.rules[1]))


@pytest.mark.parametrize("label,rule,subject,row", BROKEN, ids=[c[0] for c in BROKEN])
def test_the_status_reports_each_as_serious_and_says_what_the_engine_does(label, rule, subject, row):
    findings = permissions.stored_policy_findings({"rules": [ALLOW, rule]}, fail_closed=False)
    serious = [f for f in findings if f["serious"]]
    assert serious, f"{label}: not reported as serious"
    assert not any("refuses nothing" in f["today"] or "never applies" in f["today"] for f in serious)


def test_the_status_counts_require_rules_beside_allows_and_denies(tmp_path):
    import object_collections
    import object_permission_status
    stored = {"access_mode": "role_based", "rules": [ALLOW, GOOD, {**GOOD, "principal": "admin"}]}
    (tmp_path / "permissions").mkdir()
    object_permission_store.policy_path(tmp_path).write_text(json.dumps(stored))
    status = object_permission_status.policy_status(base_dir=tmp_path)
    assert (status["allow_rules"], status["deny_rules"], status["require_rules"]) == (1, 0, 2)
    summary = object_collections._permission_summary("t", object_permission_store.load_policy(tmp_path))
    assert (summary["allow_count"], summary["deny_count"], summary["require_count"]) == (1, 0, 2)


# --- L1: a $-variable that resolved to nothing -------------------------------------

OPS = sorted(permissions.FILTER_OPERATORS)


def _var_require(op, value="$account_id"):
    if op == "in":
        value = [value]
    return PermissionRule.require("registered", ["read"], collection="t",
                                  row_filter={"vendor": {"op": op, "value": value}})


@pytest.mark.parametrize("op", OPS)
@pytest.mark.parametrize("subject", [ZED, BLANK], ids=["no account", "blank account"])
def test_a_condition_on_a_variable_that_resolved_to_nothing_holds_for_no_row(op, subject):
    policy = PermissionPolicy(rules=(permissions.rule_from_dict(ALLOW), _var_require(op)))
    for vendor in ("acme", "", "zzz", "0"):
        assert not _allowed(policy, subject, {**ROW, "vendor": vendor}), (op, vendor)


def test_the_reviewers_case_ne_on_an_unset_account():
    policy = PermissionPolicy(rules=(permissions.rule_from_dict(ALLOW), _var_require("ne")))
    assert not _allowed(policy, ZED, {**ROW, "vendor": "acme"})
    assert _allowed(policy, ANN, {**ROW, "vendor": "globex"}), "a resolved variable is judged as before"
    assert not _allowed(policy, ANN, {**ROW, "vendor": "acme"})


def test_a_variable_the_engine_does_not_know_holds_for_no_row():
    rule = PermissionRule.require("registered", ["read"], collection="t",
                                  row_filter={"vendor": {"op": "ne", "value": "$acount_id"}})
    policy = PermissionPolicy(rules=(permissions.rule_from_dict(ALLOW), rule))
    assert not _allowed(policy, ANN, {**ROW, "vendor": "x"})


# An allow or a deny on an unresolved variable decides as before: the frozen
# engine comparison (tests/test_permission_trace.py) covers every policy
# without a require.


# --- the public require check -------------------------------------------------------

def test_failing_require_is_the_engines_require_step_alone():
    policy = permissions.policy_from_dict({"rules": [GOOD]})        # no allow: it grants nothing
    assert permissions.failing_require(ZED, "read", policy=policy, collection="t", record=MEETS) is None
    assert permissions.failing_require(ZED, "read", policy=policy, collection="t", record=ROW) is policy.rules[0]
    assert permissions.failing_require(ROOT, "read", policy=policy, collection="t", record=ROW) is None
    assert permissions.failing_require(ZED, "update", policy=policy, collection="t", record=ROW) is None
    with pytest.raises(ValueError):
        permissions.failing_require(ZED, "read", policy=None, collection="t", record=ROW)


# --- helpers that ask whether a require could refuse a row --------------------

@pytest.mark.parametrize("label,rule,subject,row", BROKEN, ids=[c[0] for c in BROKEN])
def test_a_broken_require_is_never_skipped_by_the_every_row_question(label, rule, subject, row):
    """subject_reads_every_row gates numbers folded over every row (code
    attention counts, the fringe-benefit export). It must read a broken
    require's reach as the engine does: where the engine refuses a row, the
    subject does not read every row."""
    policy = permissions.policy_from_dict({"access_mode": "role_based", "rules": [ALLOW, rule]})
    assert not _allowed(policy, subject, row)
    assert not permissions.subject_reads_every_row(subject, "t", policy=policy), label
    assert permissions.subject_reads_every_row(ROOT, "t", policy=policy)


def test_a_broken_require_on_another_collection_does_not_fence_this_one():
    policy = permissions.policy_from_dict({"access_mode": "role_based", "rules": [
        {**ALLOW, "collection": "u"}, {**GOOD, "principal": "admin"}]})
    assert permissions.subject_reads_every_row(ZED, "u", policy=policy)


def test_role_grants_and_denied_by_rule_read_a_broken_require_as_the_engine_does(tmp_path):
    import object_access
    import object_corrections
    stored = {"access_mode": "role_based",
              "rules": [{**ALLOW, "principal": "role:clerk"}, {**GOOD, "actions": ["raed"]}]}
    (tmp_path / "permissions").mkdir()
    object_permission_store.policy_path(tmp_path).write_text(json.dumps(stored))
    access = object_access.Access({"user_id": "cy", "roles": ["clerk"]}, base_dir=tmp_path)
    assert not object_corrections.role_grants(access, "update", collection="t", record=ROW)
    assert object_corrections.role_grants(access, "update", collection="t", record=MEETS)
    assert object_corrections.denied_by_rule(access, "read", "t", ROW)
    assert not object_corrections.denied_by_rule(access, "read", "t", MEETS)
