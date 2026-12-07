"""`"effect": "require"`: a restrictive rule (DRON decision A2).

A row the rule's principal reaches must match the rule's row_filter,
whoever grants the row -- an allow, the access mode, the owner fallback. A
missing (or blank) field refuses. Only an admin role bypasses it. It is
Postgres's restrictive row-level-security policy, ANDed over the permissive
ones, and it closes a reproduced hole: a tenant fence written as a deny
with `ne` lets a signed-in user with no account read every row that has no
account_id.

The engine half is here. The list, search and realtime half (every place
that reads rows under a permission filter) is tests/test_permission_require
_reads.py, through the HTTP app.
"""

from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import object_packages
import object_permission_store
import object_permissions as permissions
import object_policy_diff
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_permission_trace as trace_tests  # noqa: E402  (the frozen engine and the random policies)
from test_dron_loader_refusals import _refused_install, _write_package  # noqa: E402

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)

ZED = PermissionSubject(user_id="zed")                      # signed in, no account
ANN = PermissionSubject(user_id="ann", account_id="acme")
BOB = PermissionSubject(user_id="bob", account_id="globex")
ROOT = PermissionSubject(user_id="root", roles=("admin",))

ALLOW_ALL = PermissionRule.allow("registered", ["read", "update", "delete", "create"], collection="invoices",
                                 reason="every signed-in user")
DENY_FENCE = PermissionRule.deny("registered", ["read"], collection="invoices",
                                 row_filter={"account_id": {"op": "ne", "value": "$account_id"}},
                                 reason="the old fence")
REQUIRE_FENCE = PermissionRule.require("registered", ["read", "update", "delete", "create"], collection="invoices",
                                       row_filter={"account_id": "$account_id"}, reason="own account only")

ACME = {"id": "i1", "account_id": "acme", "owner_id": "ann"}
GLOBEX = {"id": "i2", "account_id": "globex", "owner_id": "bob"}
NO_ACCOUNT = {"id": "i3", "owner_id": "bob"}                # the key is not there at all
BLANK_ACCOUNT = {"id": "i4", "account_id": "", "owner_id": "bob"}
ROWS = (ACME, GLOBEX, NO_ACCOUNT, BLANK_ACCOUNT)


def _readable(subject, policy, rows=ROWS, action="read"):
    return [row["id"] for row in rows
            if permissions.check_permission(subject, action, policy=policy, collection="invoices",
                                            record=row, now=NOW).allowed]


# --- the hole, and the fix ---------------------------------------------------------

def test_the_reproduced_hole_a_deny_fence_lets_a_user_with_no_account_read_rows_without_one():
    """The reproduction the decision cites, kept as a test so the hole stays
    documented: the deny is written correctly and still lets Zed through."""
    policy = PermissionPolicy(rules=(ALLOW_ALL, DENY_FENCE))
    assert _readable(ZED, policy) == ["i3"]
    assert _readable(ANN, policy) == ["i1"]


def test_a_require_fence_closes_it():
    policy = PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE))
    assert _readable(ZED, policy) == []
    assert _readable(ANN, policy) == ["i1"]
    assert _readable(BOB, policy) == ["i2"]


# --- whoever grants the row --------------------------------------------------------

@pytest.mark.parametrize("grant", [
    pytest.param(PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE)), id="a broad allow"),
    pytest.param(PermissionPolicy(access_mode="registered", rules=(REQUIRE_FENCE,)), id="the registered access mode"),
    pytest.param(PermissionPolicy(access_mode="public", rules=(REQUIRE_FENCE,)), id="the public access mode"),
    pytest.param(PermissionPolicy(rules=(REQUIRE_FENCE,)), id="the owner fallback"),
    pytest.param(PermissionPolicy(rules=(
        PermissionRule.allow("registered", ["read"], collection="invoices", row_filter={"owner_id": "$user_id"}),
        REQUIRE_FENCE)), id="an own-rows allow"),
])
def test_a_require_refuses_whatever_grants_the_row(grant):
    """Bob owns i3 and i4 and holds account globex: every grant above lets
    him read them, and the require refuses both (no account on the row)."""
    for row in (NO_ACCOUNT, BLANK_ACCOUNT):
        decision = permissions.check_permission(BOB, "read", policy=grant, collection="invoices",
                                                record=row, now=NOW)
        assert decision.allowed is False
        assert (decision.code, decision.http_status, decision.reason) == ("forbidden", 403, "own account only")
    without = PermissionPolicy(access_mode=grant.access_mode,
                               rules=tuple(r for r in grant.rules if r.effect != "require"))
    assert permissions.check_permission(BOB, "read", policy=without, collection="invoices",
                                        record=NO_ACCOUNT, now=NOW).allowed, "the grant does grant"


def test_a_deny_still_wins_over_a_require_that_holds():
    sealed = PermissionRule.deny("registered", ["read"], collection="invoices", row_filter={"id": "i1"},
                                 reason="sealed")
    decision = permissions.check_permission(ANN, "read", policy=PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE, sealed)),
                                            collection="invoices", record=ACME, now=NOW)
    assert (decision.allowed, decision.reason) == (False, "sealed")


def test_a_require_never_grants():
    policy = PermissionPolicy(rules=(REQUIRE_FENCE,))
    assert not permissions.check_permission(ANN, "read", policy=policy, collection="invoices",
                                            record={"id": "x", "account_id": "acme", "owner_id": "bob"},
                                            now=NOW).allowed


# --- a missing field refuses -------------------------------------------------------

@pytest.mark.parametrize("test", [
    "acme", "$account_id",
    {"op": "eq", "value": "acme"},
    {"op": "ne", "value": "globex"},
    {"op": "in", "value": ["acme", "globex"]},
    {"op": "gte", "value": "a"},
    {"op": "ne", "value": None},
    [{"op": "ne", "value": "x"}, {"op": "ne", "value": "y"}],
])
@pytest.mark.parametrize("row", [
    {"id": "1"}, {"id": "1", "account_id": None}, {"id": "1", "account_id": ""}, {"id": "1", "account_id": "  "},
], ids=["missing", "None", "blank", "spaces"])
def test_a_missing_or_blank_field_refuses_whatever_the_operator(test, row):
    """`ne` is the operator the hole came through: against a missing field
    it holds for a deny's purposes and would hold here too, so a require
    judges a field only when the row has a value in it."""
    policy = PermissionPolicy(access_mode="registered", rules=(
        PermissionRule.require("registered", ["read"], collection="invoices", row_filter={"account_id": test}),))
    assert not permissions.check_permission(ANN, "read", policy=policy, collection="invoices",
                                            record=row, now=NOW).allowed
    present = {"id": "1", "account_id": "acme"}
    assert permissions.check_permission(ANN, "read", policy=policy, collection="invoices",
                                        record=present, now=NOW).allowed


def test_an_ordered_condition_that_cannot_be_judged_refuses():
    policy = PermissionPolicy(access_mode="registered", rules=(
        PermissionRule.require("registered", ["read"], collection="invoices",
                               row_filter={"issued": {"op": "gte", "value": "2026-01-01"}}),))
    judged = lambda value: permissions.check_permission(  # noqa: E731
        ANN, "read", policy=policy, collection="invoices", record={"id": "1", "issued": value}, now=NOW).allowed
    assert judged("2026-06-01") and not judged("2025-06-01")
    assert not judged("not a date")


# --- who it applies to, and when ---------------------------------------------------

def test_the_admin_role_bypasses_a_require_as_it_bypasses_every_rule():
    policy = PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE))
    assert _readable(ROOT, policy) == ["i1", "i2", "i3", "i4"]
    assert permissions.evaluate_permission(ROOT, "read", policy=policy, collection="invoices",
                                           record=NO_ACCOUNT, now=NOW).trace.decided_by == "admin"


def test_a_require_applies_only_to_its_principal_actions_collection_and_window():
    clerks_only = PermissionRule.require("role:clerk", ["read"], collection="invoices",
                                         row_filter={"account_id": "$account_id"})
    clerk = PermissionSubject(user_id="cy", roles=("clerk",))
    policy = PermissionPolicy(rules=(ALLOW_ALL, clerks_only))
    assert _readable(clerk, policy) == []
    assert _readable(ZED, policy) == ["i1", "i2", "i3", "i4"]               # not a clerk
    assert _readable(clerk, policy, action="update") == ["i1", "i2", "i3", "i4"]  # read only
    other = PermissionPolicy(rules=(
        PermissionRule.allow("registered", ["read"], collection="bills"),
        clerks_only))
    assert permissions.check_permission(clerk, "read", policy=other, collection="bills", record=NO_ACCOUNT,
                                        now=NOW).allowed                    # another collection
    over = PermissionPolicy(rules=(ALLOW_ALL, PermissionRule.require(
        "registered", ["read"], collection="invoices", row_filter={"account_id": "$account_id"},
        expires_at="2026-01-01T00:00:00Z")))
    assert _readable(ZED, over) == ["i1", "i2", "i3", "i4"]                 # its window has closed


def test_the_owner_principal_fences_only_the_rows_the_subject_owns():
    owners = PermissionRule.require("owner", ["read"], collection="invoices", row_filter={"account_id": "acme"})
    policy = PermissionPolicy(rules=(ALLOW_ALL, owners))
    assert _readable(BOB, policy) == ["i1"]                                  # owns i2, i3, i4: none is acme
    assert _readable(ANN, policy) == ["i1", "i2", "i3", "i4"]                # owns i1, which is acme


def test_the_collection_question_waits_for_the_row_as_a_filtered_deny_does():
    """A list, a search or a /ws subscribe asks with no record: the require
    is about rows, so the question is allowed and each row is judged later."""
    policy = PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE))
    evaluation = permissions.evaluate_permission(ZED, "read", policy=policy, collection="invoices", now=NOW)
    assert evaluation.decision.allowed
    step = [s for s in evaluation.trace.steps if s.step == "require"][0]
    assert step.outcome == "passed"
    assert [miss.why for miss in step.misses] == ["row_filter_needs_record"]


# --- the trace ---------------------------------------------------------------------

def test_a_refusal_names_the_require_rule_by_its_stable_id_as_the_one_deciding_step():
    policy = PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE))
    trace = permissions.evaluate_permission(ZED, "read", policy=policy, collection="invoices",
                                            record=NO_ACCOUNT, now=NOW).trace
    assert (trace.effect, trace.decided_by, trace.rule_id) == ("deny", "require", permissions.rule_id(REQUIRE_FENCE))
    assert [s.step for s in trace.steps if s.outcome != "passed"] == ["require"]
    step = [s for s in trace.steps if s.step == "require"][0]
    assert (step.outcome, step.rule_id, step.rule_index) == ("refused", permissions.rule_id(REQUIRE_FENCE), 1)
    assert "acme" not in json.dumps(permissions.trace_to_dict(trace)), "no record data in a trace"


def test_a_require_that_holds_is_listed_as_passed_over_and_the_allow_decides():
    policy = PermissionPolicy(rules=(ALLOW_ALL, REQUIRE_FENCE))
    trace = permissions.evaluate_permission(ANN, "read", policy=policy, collection="invoices",
                                            record=ACME, now=NOW).trace
    assert trace.decided_by == "allow"
    step = [s for s in trace.steps if s.step == "require"][0]
    assert step.outcome == "passed" and [m.why for m in step.misses] == ["row_filter_holds"]


def test_a_policy_without_a_require_rule_has_no_require_step():
    trace = permissions.evaluate_permission(ANN, "read", policy=PermissionPolicy(rules=(ALLOW_ALL,)),
                                            collection="invoices", record=ACME, now=NOW).trace
    assert [s.step for s in trace.steps] == ["admin", "deny", "access_mode", "allow"]


# --- require only ever narrows: the frozen engine, with require rules added --------

def _random_require(rng: random.Random) -> PermissionRule:
    field = rng.choice(trace_tests.FIELDS)
    test = rng.choice([rng.choice(trace_tests.POOL), "$user_id", "$account_id", "$accessible_projects",
                       {"op": rng.choice(["eq", "ne", "in", "gte"]),
                        "value": rng.choice([rng.choice(trace_tests.POOL[:-1]), ["u1", "acme"], "$user_id"])}])
    if isinstance(test, dict) and test["op"] == "in" and not isinstance(test["value"], list):
        test = {"op": "in", "value": [test["value"]]}
    return PermissionRule.require(
        rng.choice(["public", "registered", "owner", "role:a", "user:u1", "account:acme", "nobody"]),
        rng.sample(["read", "update", "delete", "create", "execute"], rng.randint(1, 3)),
        collection=rng.choice(["notes", "tasks"]),
        row_filter={field: test},
        expires_at=None if rng.random() < 0.85 else trace_tests.EARLIER,
    )


def test_with_require_rules_added_every_allow_is_the_frozen_engines_and_every_new_refusal_is_a_require():
    """Over seeded random policies: add require rules, and compare with the
    frozen pre-trace engine judging the same policy WITHOUT them. Wherever
    the live engine allows, the decision is the frozen one, whole. Wherever
    it refuses and the frozen engine did not, a require decided -- and the
    record really does not meet it. Nothing else moves."""
    rng = random.Random(20261207)
    cases = narrowed = 0
    for _ in range(400):
        base_rules = tuple(trace_tests._random_rule(rng) for _ in range(rng.randint(0, 6)))
        requires = tuple(_random_require(rng) for _ in range(rng.randint(1, 3)))
        mixed = list(base_rules + requires)
        rng.shuffle(mixed)
        mode = rng.choice(["role_based", "role_based", "private", "public", "registered"])
        live_policy = PermissionPolicy(access_mode=mode, rules=tuple(mixed))
        base_policy = PermissionPolicy(access_mode=mode, rules=tuple(r for r in mixed if r.effect != "require"))
        for _ in range(30):
            record = None if rng.random() < 0.2 else {
                f: rng.choice(trace_tests.POOL) for f in rng.sample(trace_tests.FIELDS, rng.randint(0, 6))}
            subject = trace_tests._random_subject(rng)
            action = rng.choice(["read", "update", "delete", "create", "execute"])
            collection = rng.choice(["notes", "tasks"])
            now = rng.choice(trace_tests.CORNER_TIMES)
            kwargs = dict(collection=collection, record=record, now=now)
            try:
                frozen = trace_tests._frozen_check_permission(subject, action, policy=base_policy, **kwargs)
            except ValueError:
                with pytest.raises(ValueError):
                    permissions.check_permission(subject, action, policy=live_policy, **kwargs)
                continue
            try:
                live = permissions.evaluate_permission(subject, action, policy=live_policy, **kwargs)
            except ValueError:
                # Only a require's own filter may raise where the frozen
                # engine did not; none of these has an unknown operator.
                raise
            cases += 1
            if live.decision.allowed or live.trace.decided_by != "require":
                assert live.decision == frozen or (trace_tests.owner_deferral(
                    subject, action, policy=live_policy, live=live.decision, **kwargs)), (
                    subject, action, record, live_policy)
                continue
            narrowed += frozen.allowed
            rule = [r for r in requires if permissions.rule_id(r) == live.trace.rule_id][0]
            assert record is not None
            assert not permissions._require_holds(record, rule.row_filter, subject or PermissionSubject(),
                                                  collection=collection)
    assert cases > 5000 and narrowed > 100, (cases, narrowed)


# --- what may be declared -----------------------------------------------------------

GOOD = {"effect": "require", "principal": "registered", "actions": ["read"], "collection": "invoices",
        "row_filter": {"account_id": "$account_id"}, "reason": "own account only"}


@pytest.mark.parametrize("change, key", [
    ({"row_filter": None}, "row_filter"),
    ({"row_filter": {}}, "row_filter"),
    ({"collection": None}, "collection"),
    ({"object_id": "site_invoices"}, "object_id"),
    ({"fields": ["id"]}, "fields"),
    ({"denied_fields": ["memo"]}, "denied_fields"),
    ({"on_behalf": True}, "on_behalf"),
    ({"principal": "owner_fallback"}, "principal"),
])
def test_a_require_outside_its_one_shape_is_refused_naming_the_key(change, key):
    rule = {k: v for k, v in {**GOOD, **change}.items() if v is not None}
    with pytest.raises(ValueError):
        permissions.check_rule_declaration(rule)
    assert key in [k for k, _message in permissions.rule_declaration_problems(rule)]


def test_the_good_shape_and_a_time_window_are_accepted():
    permissions.check_rule_declaration(GOOD)
    permissions.check_rule_declaration({**GOOD, "valid_from": "2026-01-01", "expires_at": "2027-01-01"})
    permissions.check_rule_declaration({**GOOD, "principal": "owner"})
    assert permissions.rule_from_dict(GOOD).effect == "require"


def test_saving_a_policy_holds_a_require_to_dron_like_any_rule(tmp_path):
    bad = {k: v for k, v in GOOD.items() if k != "row_filter"}
    with pytest.raises(permissions.PolicyDeclarationError) as refused:
        object_permission_store.replace_policy({"rules": [bad]}, tmp_path)
    assert [(p["index"], p["key"]) for p in refused.value.problems] == [(0, "row_filter")]
    assert not object_permission_store.policy_path(tmp_path).exists()
    object_permission_store.replace_policy({"rules": [GOOD]}, tmp_path)
    assert object_permission_store.load_policy(tmp_path).rules[0].effect == "require"


def test_a_stored_require_with_no_row_filter_is_a_serious_finding():
    """A file a hand edit left that way is still read (a box never stops
    serving over its own file), strictly: no row meets the require
    (tests/test_permission_require_strict.py), and the status surfaces
    report it as serious."""
    stored = {"rules": [{k: v for k, v in GOOD.items() if k != "row_filter"}]}
    findings = permissions.stored_policy_findings(stored, fail_closed=False)
    assert [(f["key"], f["serious"]) for f in findings if f["key"] == "row_filter"] == [("row_filter", True)]
    misspelt = {"rules": [{**{k: v for k, v in GOOD.items() if k != "row_filter"}, "rowfilter": GOOD["row_filter"]}]}
    assert any(f["serious"] for f in permissions.stored_policy_findings(misspelt, fail_closed=False))


# --- the policy diff ---------------------------------------------------------------

def _diff(before_rules, after_rules):
    as_dict = lambda rules: permissions.policy_to_dict(PermissionPolicy(rules=tuple(rules)))  # noqa: E731
    return object_policy_diff.compute_policy_diff(as_dict(before_rules), as_dict(after_rules))


def test_removing_a_require_is_a_loosening_and_adding_one_tightens():
    removed = _diff([ALLOW_ALL, REQUIRE_FENCE], [ALLOW_ALL])
    assert [(c["kind"], c["effect"]) for c in removed["changes"]] == [("rule_removed", "loosens")]
    added = _diff([ALLOW_ALL], [ALLOW_ALL, REQUIRE_FENCE])
    assert [(c["kind"], c["effect"]) for c in added["changes"]] == [("rule_added", "tightens")]


def test_widening_a_requires_filter_or_its_actions_is_a_loosening():
    wider = PermissionRule.require("registered", ["read", "update", "delete", "create"], collection="invoices",
                                   row_filter={"account_id": {"op": "in", "value": ["$account_id", "shared"]}})
    changed = _diff([REQUIRE_FENCE], [wider])
    assert [(c["kind"], c["effect"]) for c in changed["changes"]] == [("rule_changed", "loosens")]
    fewer = PermissionRule.require("registered", ["read"], collection="invoices",
                                   row_filter={"account_id": "$account_id"})
    assert _diff([REQUIRE_FENCE], [fewer])["changes"][0]["effect"] == "loosens"
    assert _diff([fewer], [REQUIRE_FENCE])["changes"][0]["effect"] == "tightens"


# --- packages, and the DRON version ------------------------------------------------

def _require_rules_file():
    return {"rules": [{"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "widgets",
                       "reason": "everyone signed in reads widgets"},
                      {"effect": "require", "principal": "registered", "actions": ["read"], "collection": "widgets",
                       "row_filter": {"account_id": "$account_id"}, "reason": "own account only"}]}


@pytest.mark.parametrize("manifest_extra", [{}, {"dron": "0.2"}, {"dron": "0.1"}])
def test_a_package_shipping_a_require_must_declare_dron_0_3(tmp_path, manifest_extra):
    message = _refused_install(tmp_path, rules=_require_rules_file(), manifest_extra=manifest_extra)
    assert "ships a require rule" in message and '"dron": "0.3"' in message


def test_the_dry_run_says_so_too(tmp_path):
    packages, data = tmp_path / "packages", tmp_path / "data"
    _write_package(packages, rules=_require_rules_file())
    plan = object_packages.dry_run_package("widgets", root=packages, base_dir=data, object_roots=[tmp_path])
    assert not plan["safe_to_install"]
    assert any("ships a require rule" in warning for warning in plan["warnings"])


def test_a_package_declaring_0_3_installs_its_require_rule(tmp_path):
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages, rules=_require_rules_file(), manifest_extra={"dron": "0.3"})
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    stored = json.loads(object_permission_store.policy_path(data).read_text())
    assert [rule["effect"] for rule in stored["rules"]] == ["allow", "require"]


@pytest.mark.parametrize("version", ["0.2", "0.1"])
def test_a_package_declaring_an_older_minor_without_require_installs_unchanged(tmp_path, version):
    packages, data, objects = tmp_path / "packages", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _write_package(packages, manifest_extra={"dron": version})
    object_packages.install_package("widgets", root=packages, base_dir=data, object_roots=[objects])
    assert [rule["effect"] for rule in
            json.loads(object_permission_store.policy_path(data).read_text())["rules"]] == ["allow"]


def test_a_misspelt_require_rule_in_a_package_is_refused_by_the_dron_check(tmp_path):
    rules = _require_rules_file()
    del rules["rules"][1]["row_filter"]
    message = _refused_install(tmp_path, rules=rules, manifest_extra={"dron": "0.3"})
    assert "row_filter" in message
