"""Row-filter pushdown may hide nothing: slow path == planner + index, forever.

What this protects. With ``DBBASIC_ROW_FILTER_INDEX=on`` a permission-
filtered list no longer runs ``check_permission`` on every row of the
collection. ``object_permissions.plan_row_filter`` derives, from the policy
and the subject alone, a set of equality lookups whose rows are a SUPERSET
of what the engine would allow; ``object_records`` turns the lookups into
row positions through a per-field index; the real, unmodified
``check_permission`` then runs on those candidates only.

The engine stays the final authority, so a planner or index bug can never
SHOW a row. It can HIDE one, silently: no error, no leak, just a user who
no longer sees a note they own. Nothing but a differential test notices
that, so this file is one:

  - random policies, subjects and records: the rows the slow path allows
    and the rows the pushdown allows must be identical, in identical
    order, and an engine error (an unknown filter operator) must be the
    same error -- compared with the planner told the check time and not
    told it;
  - every rule shipped in ``packages/*/permissions/`` through the same
    comparison;
  - the None / missing / empty table pinned in
    ``tests/test_permission_missing_column.py``, through the pushdown;
  - MUTANTS: fourteen deliberately broken planners / indexes, each of which
    the differential must catch. A differential test that cannot fail is
    the failure mode this exists to rule out (AGENTS.md: "break the fix
    and confirm the test fails"). ``none_bucket`` -- the mutant the
    prototype shipped with -- is gone on purpose: after the engine's
    fail-closed fix it describes the CORRECT behaviour.

The generator is ported from the prototype that argued for this design,
``scripts/bench/experiments/row_filter_pushdown.py``, which keeps its own
independent planner and remains runnable as a second oracle.

RUNNING MORE CASES. The normal suite runs 6,000 random cases and 3,000
shipped-rule cases, each compared twice (about two seconds in all). Before
changing the engine, the planner or the index, run a large one::

    DBBASIC_ROW_FILTER_FUZZ_CASES=400000 .venv-jit/bin/python -m pytest -q \\
        -p no:cacheprovider tests/test_row_filter_pushdown.py

(measured: 2 min 40 s for 400,000 -- the shipped-rule test runs half the
count and is the slower half). ``DBBASIC_ROW_FILTER_FUZZ_SEED`` changes the
seed.
"""

from __future__ import annotations

import dataclasses
import json
import os
import random
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

import pytest

import object_permissions as permissions
import object_records

ROOT = Path(__file__).resolve().parents[1]

FUZZ_CASES = int(os.environ.get("DBBASIC_ROW_FILTER_FUZZ_CASES", "6000"))
FUZZ_SEED = int(os.environ.get("DBBASIC_ROW_FILTER_FUZZ_SEED", "20261128"))
MUTANT_BUDGET = 60_000          # cases a mutant may survive before the test calls it uncaught

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)      # the instant every check in this file runs at


# --- the two paths being compared ---------------------------------------------


def visible_slow(records, subject, action, *, policy, collection, now) -> list[int]:
    """Today's behaviour: the real engine on every row. Allowed positions."""
    check = permissions.check_permission
    return [
        position
        for position, record in enumerate(records)
        if check(subject, action, policy=policy, collection=collection, record=record, now=now).allowed
    ]


def buckets_for(records):
    """The real index builder over an in-memory list, one field at a time."""
    built: dict[str, Any] = {}

    def lookup(field):
        if field not in built:
            built[field] = object_records._build_field_buckets(records, field)
        return built[field]

    return lookup


def visible_pushdown(records, subject, action, *, policy, collection, now, plan_now):
    """The real engine on the planner's candidates only. (allowed positions, plan)."""
    plan = permissions.plan_row_filter(
        subject, action, policy=policy, collection=collection, now=plan_now
    )
    positions = None
    if plan.groups is not None:
        positions = object_records.candidate_positions(plan.groups, buckets_for(records))
    if positions is None:
        positions = range(len(records))
    check = permissions.check_permission
    allowed = [
        position
        for position in positions
        if check(subject, action, policy=policy, collection=collection, record=records[position], now=now).allowed
    ]
    return allowed, plan


def _outcome(fn) -> tuple:
    try:
        return ("rows", tuple(fn()))
    except Exception as exc:  # noqa: BLE001 - an engine error is part of the behaviour compared
        return ("raised", type(exc).__name__, str(exc))


@dataclasses.dataclass
class Case:
    policy: permissions.PermissionPolicy
    subject: permissions.PermissionSubject | None
    action: str
    collection: str | None
    records: list[dict[str, Any]]


def compare(case: Case, pinned: bool):
    """(same?, slow outcome, pushdown outcome, plan). Checks always run at T0;
    the planner is told T0 (`pinned`) or told nothing (conservative)."""
    kwargs = dict(policy=case.policy, collection=case.collection, now=T0)
    slow = _outcome(lambda: visible_slow(case.records, case.subject, case.action, **kwargs))
    plans: list[Any] = []

    def fast_rows():
        allowed, plan = visible_pushdown(
            case.records, case.subject, case.action, plan_now=T0 if pinned else None, **kwargs
        )
        plans.append(plan)
        return allowed

    fast = _outcome(fast_rows)
    plan = plans[0] if plans else permissions.plan_row_filter(
        case.subject, case.action, policy=case.policy, collection=case.collection,
        now=T0 if pinned else None,
    )
    return slow == fast, slow, fast, plan


# --- generator (ported from the prototype) ------------------------------------

POOL = ["u1", "u2", "u3", "", "a", "b", "p1", "p2", "p3", "true", "false", "1", "2", "10", "None", "r1", "r2"]
FIELDS = ["id", "owner_id", "user_id", "created_by", "project_id", "is_public", "status", "account_id", "n", "when"]
VARIABLES = ["$user_id", "$account_id", "$accessible_projects", "$owned_projects", "$writable_projects",
             "$shared_records", "$writable_shared_records", "$not_a_variable"]
STAMPS = ["2020-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "2026-06-01T00:00:00Z", "2026-06-01T00:00:00+00:00",
          "2026-01-01T00:00:00", "2026-06-02", "not a time", ""]
COLLECTIONS = ["notes", "tasks"]


def _subset(rng: random.Random, items: Sequence[Any], most: int) -> tuple:
    return tuple(rng.sample(list(items), rng.randint(0, min(most, len(items)))))


def gen_record(rng: random.Random) -> dict[str, Any]:
    record: dict[str, Any] = {}
    for field in FIELDS:
        if rng.random() < 0.75:
            roll = rng.random()
            if roll < 0.03:
                record[field] = None
            elif roll < 0.06:
                record[field] = rng.choice([1, 2, 10, True, 1.0])
            elif field == "n":
                record[field] = rng.choice(["1", "2", "10", "2.5", "", "x"])
            elif field == "when":
                record[field] = rng.choice(["2026-01-01", "2026-06-01T00:00:00Z", "2025-12-31", "", "soon"])
            else:
                record[field] = rng.choice(POOL)
    return record


def gen_value(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.42:
        return rng.choice(POOL)
    if roll < 0.74:
        return rng.choice(VARIABLES)
    if roll < 0.79:
        return None
    if roll < 0.84:
        return rng.choice([1, 2, 10, True, False, 2.5])
    if roll < 0.90:
        return [rng.choice(POOL) for _ in range(rng.randint(0, 3))]      # NOT conditions: eq against str(list)
    if roll < 0.93:
        return {"value": rng.choice(POOL)}                               # a dict without "op"
    if roll < 0.96:
        return tuple(rng.choice(POOL) for _ in range(rng.randint(0, 3)))  # only reachable from Python callers
    return rng.choice(POOL)


def gen_condition(rng: random.Random) -> dict[str, Any]:
    roll = rng.random()
    if roll < 0.30:
        operator: Any = "eq"
    elif roll < 0.55:
        operator = "in"
    elif roll < 0.70:
        operator = "ne"
    elif roll < 0.90:
        operator = rng.choice(["gte", "lte", "gt", "lt"])
    elif roll < 0.96:
        operator = rng.choice([" EQ ", "IN", None, "", "Ne"])            # normalised by the engine
    else:
        operator = rng.choice(["like", "contains", 5])                   # unknown: the engine raises
    if operator in ("in", "IN") and rng.random() < 0.7:
        value: Any = rng.choice([
            [rng.choice(POOL) for _ in range(rng.randint(0, 4))],
            rng.choice(VARIABLES),
            [rng.choice(POOL), None, 2],
            tuple(rng.choice(POOL) for _ in range(2)),
        ])
    else:
        value = gen_value(rng)
    return {"op": operator, "value": value}


def gen_expected(rng: random.Random) -> Any:
    roll = rng.random()
    if roll < 0.50:
        return gen_value(rng)
    if roll < 0.80:
        return gen_condition(rng)
    if roll < 0.95:
        return [gen_condition(rng) for _ in range(rng.randint(1, 3))]
    return [gen_condition(rng), rng.choice(POOL)]                        # mixed list: one eq against str(list)


def gen_rule(rng: random.Random) -> permissions.PermissionRule:
    roll = rng.random()
    if roll < 0.20:
        principal = "public"
    elif roll < 0.42:
        principal = "registered"
    elif roll < 0.57:
        principal = "owner"
    elif roll < 0.72:
        principal = "role:" + rng.choice(["sales", "editor", "admin"])
    elif roll < 0.82:
        principal = "user:" + rng.choice(["u1", "u2", ""])
    elif roll < 0.89:
        principal = "account:" + rng.choice(["a", "b"])
    elif roll < 0.96:
        principal = "subscription:" + rng.choice(["pro", "basic"])
    else:
        principal = rng.choice(["nobody", "", "Owner", "role:"])
    actions = frozenset({"*"}) if rng.random() < 0.10 else frozenset(
        rng.sample(["read", "update", "delete", "create", "execute", "share"], rng.randint(1, 3)))
    keys = rng.choices([0, 1, 2, 3], weights=[20, 50, 22, 8])[0]
    return permissions.PermissionRule(
        effect=rng.choices(["allow", "deny", "Allow"], weights=[68, 30, 2])[0],
        actions=actions,
        principal=principal,
        collection=rng.choices([None, "notes", "tasks"], weights=[25, 55, 20])[0],
        object_id=None if rng.random() < 0.93 else "obj1",
        row_filter={field: gen_expected(rng) for field in rng.sample(FIELDS, keys)},
        valid_from=None if rng.random() < 0.82 else rng.choice(STAMPS),
        expires_at=None if rng.random() < 0.82 else rng.choice(STAMPS),
    )


def gen_policy(rng: random.Random) -> permissions.PermissionPolicy:
    mode = rng.choices(
        ["role_based", "private", "public", "registered", "subscription", "password", "ROLE_BASED", "bogus"],
        weights=[50, 15, 7, 7, 7, 7, 4, 3])[0]
    user_roles = {user: _subset(rng, ["sales", "editor", "admin"], 2) for user in ("u1", "u2", "") if rng.random() < 0.25}
    admin_roles = rng.choices([("admin", "superuser"), ("editor",), ()], weights=[85, 10, 5])[0]
    return permissions.PermissionPolicy(
        access_mode=mode, user_roles=user_roles, admin_roles=admin_roles,
        rules=tuple(gen_rule(rng) for _ in range(rng.randint(0, 7))),
    )


def gen_subject(rng: random.Random) -> permissions.PermissionSubject | None:
    if rng.random() < 0.02:
        return None
    roll = rng.random()
    user_id: Any = None if roll < 0.15 else "" if roll < 0.20 else 2 if roll < 0.21 else rng.choice(["u1", "u2", "u3", "None", "x"])
    roles = tuple(r for r, chance in (("sales", 0.3), ("editor", 0.3), ("admin", 0.04), ("superuser", 0.02)) if rng.random() < chance)
    shared = {c: _subset(rng, POOL, 4) for c in COLLECTIONS if rng.random() < 0.4}
    return permissions.PermissionSubject(
        user_id=user_id,
        account_id=rng.choice([None, "a", "b"]),
        roles=roles,
        subscriptions=_subset(rng, ["pro", "basic"], 2),
        project_ids=_subset(rng, POOL, 4),
        owned_project_ids=_subset(rng, POOL, 3),
        writable_project_ids=_subset(rng, POOL, 2),
        shared_records=shared,
        writable_shared_records={c: v[:1] for c, v in shared.items()},
    )


def describe(case: Case, pinned: bool) -> str:
    same, slow, fast, plan = compare(case, pinned)
    rules = "\n".join(
        f"      {r.effect} {r.principal} {sorted(r.actions)} collection={r.collection!r} object_id={r.object_id!r} "
        f"row_filter={dict(r.row_filter)!r} valid_from={r.valid_from!r} expires_at={r.expires_at!r}"
        for r in case.policy.rules)
    return (
        f"planner told the time: {pinned}; action={case.action!r} collection={case.collection!r}\n"
        f"    policy: access_mode={case.policy.access_mode!r} admin_roles={case.policy.admin_roles!r} "
        f"user_roles={dict(case.policy.user_roles)!r}\n{rules}\n"
        f"    subject: {case.subject!r}\n    records: {case.records!r}\n"
        f"    slow     -> {slow}\n    pushdown -> {fast}\n    plan     -> {plan}")


def minimize(case: Case, pinned: bool) -> Case:
    """Greedy shrink: drop rules, rows and filter keys while the mismatch survives."""
    def differs(candidate: Case) -> bool:
        return not compare(candidate, pinned)[0]

    changed = True
    while changed:
        changed = False
        for i in range(len(case.policy.rules) - 1, -1, -1):
            rules = case.policy.rules[:i] + case.policy.rules[i + 1:]
            trial = dataclasses.replace(case, policy=dataclasses.replace(case.policy, rules=rules))
            if differs(trial):
                case, changed = trial, True
        for i in range(len(case.records) - 1, -1, -1):
            trial = dataclasses.replace(case, records=case.records[:i] + case.records[i + 1:])
            if differs(trial):
                case, changed = trial, True
        for i, rule in enumerate(case.policy.rules):
            for key in list(rule.row_filter):
                smaller = dataclasses.replace(rule, row_filter={k: v for k, v in rule.row_filter.items() if k != key})
                rules = case.policy.rules[:i] + (smaller,) + case.policy.rules[i + 1:]
                trial = dataclasses.replace(case, policy=dataclasses.replace(case.policy, rules=rules))
                if differs(trial):
                    case, rule, changed = trial, smaller, True
    return case


def fuzz(cases: int, seed: int, *, stop_at_first: bool = False, policy_source=None,
         fields: Sequence[str] | None = None) -> dict:
    """`cases` distinct (subject, action, policy, collection, records) comparisons,
    each against BOTH planner time modes."""
    rng = random.Random(seed)
    stats = {"cases": 0, "mismatches": 0, "fallback": 0, "indexed": 0, "empty_plan": 0, "slow_raised": 0,
             "none_visible": 0, "some_visible": 0, "all_visible": 0, "rows_in_indexed": 0, "candidates": 0,
             "visible_in_indexed": 0, "revealed": 0, "first": None}
    while stats["cases"] < cases:
        policy = policy_source(rng) if policy_source else gen_policy(rng)
        if fields is None:
            records = [gen_record(rng) for _ in range(rng.choice([0, 1, 2, 5, 8, 12, 20, 30]))]
        else:
            records = [{f: rng.choice(POOL) for f in fields if rng.random() < 0.8}
                       for _ in range(rng.choice([0, 3, 10, 25]))]
        if records and rng.random() < 0.15:
            records.append(dict(rng.choice(records)))                    # duplicate row, duplicate id
        for _ in range(6):
            subject = gen_subject(rng)
            action = rng.choices(["read", "update", "delete", "create", "execute", "READ", "share"],
                                 weights=[55, 12, 8, 5, 8, 6, 6])[0]
            collection = rng.choices(["notes", "tasks", None], weights=[70, 25, 5])[0]
            if policy_source:
                collection = rng.choice(sorted({r.collection for r in policy.rules if r.collection}))
            case = Case(policy, subject, action, collection, records)
            stats["cases"] += 1
            for pinned in (True, False):
                same, slow, fast, plan = compare(case, pinned)
                if slow[0] == fast[0] == "rows" and not set(fast[1]) <= set(slow[1]):
                    stats["revealed"] += 1                               # must be impossible: the engine decides
                if not same:
                    stats["mismatches"] += 1
                    if stats["first"] is None:
                        stats["first"] = (case, pinned, stats["cases"])
                    if stop_at_first:
                        return stats
            if slow[0] == "raised":
                stats["slow_raised"] += 1
                continue
            seen = len(slow[1])
            stats["none_visible" if seen == 0 else "all_visible" if seen == len(records) else "some_visible"] += 1
            if plan.groups is None:
                stats["fallback"] += 1
            else:
                positions = object_records.candidate_positions(plan.groups, buckets_for(records))
                stats["indexed"] += 1
                stats["empty_plan"] += not positions
                stats["rows_in_indexed"] += len(records)
                stats["candidates"] += len(positions or ())
                stats["visible_in_indexed"] += seen
    return stats


def _report(stats: dict) -> str:
    if stats["first"] is None:
        return "no mismatch"
    case, pinned, at = stats["first"]
    return f"first mismatch at case {at}, minimized:\n    {describe(minimize(case, pinned), pinned)}"


# --- the permanent differential ----------------------------------------------


def test_random_policies_subjects_and_records_see_identical_rows_through_slow_path_and_pushdown():
    """The claim of the whole feature. A failure here means some user would
    silently lose rows (or an engine error would be swallowed) with the flag
    on; the message carries a minimized reproduction."""
    stats = fuzz(FUZZ_CASES, FUZZ_SEED)

    assert stats["mismatches"] == 0, _report(stats)
    assert stats["revealed"] == 0
    # ...and the comparison was not vacuous: plenty of plans really narrowed,
    # plenty of subjects saw some-but-not-all rows, and the error path ran.
    assert stats["indexed"] > stats["cases"] // 2, stats
    assert stats["indexed"] - stats["empty_plan"] > stats["cases"] // 10, stats
    assert stats["some_visible"] > stats["cases"] // 10, stats
    assert stats["fallback"] > stats["cases"] // 10, stats
    assert stats["slow_raised"] > 0, stats
    assert stats["candidates"] < stats["rows_in_indexed"] // 4, stats      # it really is a narrowing


# --- every rule that ships ----------------------------------------------------


def shipped_rules() -> list[permissions.PermissionRule]:
    rules: list[permissions.PermissionRule] = []
    for path in sorted((ROOT / "packages").glob("*/permissions/*.json")):
        payload = json.loads(path.read_text())
        for raw in payload.get("rules", []) if isinstance(payload, dict) else []:
            rules.append(permissions.rule_from_dict(raw))
    return rules


def test_every_shipped_package_rule_sees_identical_rows_through_slow_path_and_pushdown():
    """The rules real installs run (246 of them when this was written), in
    shipped order, a few collections at a time plus the collection-less
    rules, against random subjects and records over the fields those rules
    name. The random-policy fuzz above is adversarial; this is the shapes
    that are actually deployed."""
    shipped = shipped_rules()
    assert len(shipped) >= 200, "packages/*/permissions/*.json no longer found: this test would be vacuous"
    by_collection: dict[str, list[permissions.PermissionRule]] = {}
    for rule in shipped:
        if rule.collection:
            by_collection.setdefault(rule.collection, []).append(rule)
    filtered = sorted(name for name, rules in by_collection.items() if any(r.row_filter for r in rules))
    fields = sorted({key for rule in shipped for key in rule.row_filter} | set(permissions.OWNER_KEYS) | {"id"})

    def source(rng: random.Random) -> permissions.PermissionPolicy:
        names = set(rng.sample(sorted(by_collection), 3)) | {rng.choice(filtered)}
        rules = tuple(r for r in shipped if r.collection in names or r.collection is None)
        mode = rng.choices(["role_based", "private", "public"], weights=[80, 15, 5])[0]
        return permissions.PermissionPolicy(access_mode=mode, rules=rules)

    stats = fuzz(max(FUZZ_CASES // 2, 1000), FUZZ_SEED + 1, policy_source=source, fields=fields)

    assert stats["mismatches"] == 0, _report(stats)
    assert stats["revealed"] == 0
    assert stats["indexed"] > stats["cases"] // 4, stats
    assert stats["some_visible"] > 0, stats


def test_all_shipped_rules_installed_at_once_plan_every_filtered_collection_for_a_plain_user():
    """The full-install shape (every package's rules in one policy), one
    collection at a time, for the subjects a real install has. Also pins
    what the feature is FOR: a signed-in user with no roles must be planned
    from the index -- not "all rows" -- for the collections whose only read
    rules are row-filtered, or the flag would be on and do nothing."""
    shipped = shipped_rules()
    policy = permissions.PermissionPolicy(access_mode="role_based", rules=tuple(shipped))
    collections = sorted({rule.collection for rule in shipped if rule.collection})
    fields = sorted({key for rule in shipped for key in rule.row_filter} | set(permissions.OWNER_KEYS) | {"id"})
    rng = random.Random(FUZZ_SEED + 2)
    subjects = [
        permissions.PermissionSubject.anonymous(),
        permissions.PermissionSubject(user_id="u1"),
        permissions.PermissionSubject(user_id="u2", account_id="a", project_ids=("p1", "p2"),
                                      owned_project_ids=("p3",), writable_project_ids=("p1",),
                                      shared_records={name: ("r1", "u1") for name in collections}),
        permissions.PermissionSubject(user_id="u3", roles=("editor", "sales", "staff", "manager")),
        permissions.PermissionSubject(user_id="admin", roles=("admin",)),
    ]
    planned_for_plain_user = set()
    for collection in collections:
        records = [{f: rng.choice(POOL) for f in fields if rng.random() < 0.8} for _ in range(25)]
        for subject in subjects:
            for action in ("read", "update", "delete"):
                case = Case(policy, subject, action, collection, records)
                for pinned in (True, False):
                    same, _slow, _fast, plan = compare(case, pinned)
                    assert same, describe(case, pinned)
                if subject is subjects[1] and action == "read" and plan.groups is not None:
                    planned_for_plain_user.add(collection)

    assert {"notes", "tasks", "projects"} <= planned_for_plain_user
    assert len(planned_for_plain_user) > len(collections) // 2, sorted(planned_for_plain_user)


# --- the pinned None / missing / empty table, through the pushdown -------------


def test_comparison_table_holds_through_the_pushdown():
    """tests/test_permission_missing_column.py pins what `eq` / `in` / `ne` /
    the ordered operators do with a missing, None or empty field. The
    planner narrows on `eq` and `in` and on nothing else, so for every row
    of that table the candidates must still contain every record the table
    says matches -- and the answer must be the table's, not merely
    "the same as the slow path"."""
    import test_permission_missing_column as table

    states = {"missing": table.MISSING, "None": None, "empty": ""}
    checked = 0
    for op, expected, subject, outcomes in table.COMPARISON_TABLE:
        records = [table.record_with("f", states.get(state, state)) for state in outcomes]
        # An allow rule is checked here, and an allow does not match a
        # comparison that cannot be judged ("UNKNOWN" in the table).
        want = [position for position, matches in enumerate(outcomes.values()) if matches is True]
        shapes = [{"op": op, "value": expected}] + ([expected] if op == "eq" else [])
        for shape in shapes:
            policy = permissions.PermissionPolicy(
                access_mode="role_based",
                rules=(permissions.PermissionRule.allow("public", ["read"], collection="t", row_filter={"f": shape}),),
            )
            for plan_now in (T0, None):
                allowed, plan = visible_pushdown(
                    records, subject, "read", policy=policy, collection="t", now=T0, plan_now=plan_now
                )
                # `id`/`name` never make the subject an owner here, so the rule alone decides.
                assert allowed == want, (op, expected, shape, plan)
                assert (plan.groups is not None) == (op in ("eq", "in")), (op, plan)
                checked += 1
    assert checked >= 2 * len(table.COMPARISON_TABLE)


def test_the_engine_and_the_planner_share_one_statement_of_equality_and_membership():
    """`eq` and `in` are decided by ONE function, _equality_match_values:
    the engine tests a row against the set it returns and the planner looks
    the same set up in the index. This pins that function to the rule as it
    is written down (docs/permissions-model.md, COMPARISON_TABLE) with an
    independent restatement over a grid of awkward values -- so a change to
    what `eq` means is a decision made here, in the open, for the engine
    and the planner at once, rather than something one of them drifts into."""
    actuals = [None, "", "7", "a", "None", "['a']", "('a',)", "True", "1", "1.0", "{'value': 'a'}"]
    expecteds = [None, "", "7", 7, "a", True, 1, 1.0, (), ("a",), ("a", None), (None,), ("", "7"), (1, "1"),
                 [], ["a"], ["a", None], [None], {"a"}, frozenset({"7", None}), {"value": "a"}]
    for actual in actuals:
        for expected in expecteds:
            if isinstance(expected, tuple):                       # a set-valued $-variable
                eq = actual is not None and actual in {str(m) for m in expected if m is not None}
            else:
                eq = actual is not None and expected is not None and actual == str(expected)
            members = expected if isinstance(expected, (list, tuple, set, frozenset)) else (expected,)
            contained = actual is not None and actual in {str(m) for m in members if m is not None}
            case = (actual, expected)

            assert permissions._condition_matches("eq", actual, expected) is eq, case
            assert permissions._condition_matches("in", actual, expected) is contained, case
            assert (actual in permissions._plan_condition_values("eq", expected)) is eq or actual is None, case
            assert (actual in permissions._plan_condition_values("in", expected)) is contained or actual is None, case
            assert None not in permissions._plan_condition_values("eq", expected), case
            assert None not in permissions._plan_condition_values("in", expected), case
    assert permissions._EQUALITY_FILTER_OPERATORS == {"eq", "in"}
    for other in sorted(permissions.FILTER_OPERATORS - permissions._EQUALITY_FILTER_OPERATORS):
        assert permissions._plan_condition_values(other, "7") is None


def test_the_owner_keys_are_one_constant_read_by_the_engine_and_the_planner(monkeypatch):
    """Ownership is `any owner key == user id`. If the engine learns a new
    owner key and the planner does not, every row owned through it vanishes
    from lists with the flag on. They read the same tuple, so they cannot."""
    record = {"id": "1", "maintainer_id": "u1"}
    policy = permissions.PermissionPolicy(access_mode="role_based")
    subject = permissions.PermissionSubject(user_id="u1")
    assert visible_slow([record], subject, "read", policy=policy, collection="t", now=T0) == []

    monkeypatch.setattr(permissions, "OWNER_KEYS", permissions.OWNER_KEYS + ("maintainer_id",))

    assert visible_slow([record], subject, "read", policy=policy, collection="t", now=T0) == [0]
    allowed, plan = visible_pushdown([record], subject, "read", policy=policy, collection="t", now=T0, plan_now=T0)
    assert allowed == [0] and "maintainer_id" in plan.fields()


def test_a_field_that_is_missing_or_none_is_in_no_bucket_and_an_empty_string_is_an_ordinary_value():
    """The index half of the fail-closed rule. A "rows lacking the field"
    bucket is what the old engine needed (eq against an unresolved variable
    matched them); now nothing can match such a row, so the index must not
    offer one -- and must not fold "" into it either."""
    records = [{"f": "a"}, {}, {"f": None}, {"f": ""}, {"f": 7}, {"f": "a"}, {"f": True}]

    buckets = object_records._build_field_buckets(records, "f")

    assert {key: list(positions) for key, positions in buckets.items()} == {
        "a": [0, 5], "": [3], "7": [4], "True": [6],
    }


# --- mutants: each deliberate bug must be caught --------------------------------


def _wrap_plan(monkeypatch, transform):
    original = permissions.plan_row_filter

    def mutated(*args, **kwargs):
        plan = original(*args, **kwargs)
        if plan.groups is None:
            return plan
        return dataclasses.replace(plan, groups=transform(plan.groups))

    monkeypatch.setattr(permissions, "plan_row_filter", mutated)


def _mutant_no_owner_fallback(monkeypatch):
    monkeypatch.setattr(permissions, "_plan_owner_fallback_group", lambda actor, action: None)


def _mutant_owner_one_key(monkeypatch):
    monkeypatch.setattr(
        permissions, "_plan_owner_option",
        lambda user_id: ((permissions.OWNER_KEYS[0], frozenset({user_id})),),
    )


def _mutant_values(monkeypatch, change):
    original = permissions._plan_condition_values
    monkeypatch.setattr(permissions, "_plan_condition_values", lambda op, resolved: change(original, op, resolved))


def _mutant_empty_string(monkeypatch):
    def change(original, op, resolved):
        values = original(op, resolved)
        return None if values is None else frozenset(values) - {""}
    _mutant_values(monkeypatch, change)


def _mutant_in_scalar(monkeypatch):
    def change(original, op, resolved):
        if op == "in" and not isinstance(resolved, (tuple, list, set, frozenset)):
            return frozenset()
        return original(op, resolved)
    _mutant_values(monkeypatch, change)


def _mutant_tuple_as_scalar(monkeypatch):
    def change(original, op, resolved):
        if op == "eq" and isinstance(resolved, tuple):
            return frozenset({str(resolved)})
        return original(op, resolved)
    _mutant_values(monkeypatch, change)


def _mutant_ne_as_eq(monkeypatch):
    def change(original, op, resolved):
        return original("eq" if op == "ne" else op, resolved)
    _mutant_values(monkeypatch, change)


def _mutant_range_as_eq(monkeypatch):
    def change(original, op, resolved):
        return original("eq" if op in ("gte", "lte") else op, resolved)
    _mutant_values(monkeypatch, change)


def _mutant_time_prune(monkeypatch):
    monkeypatch.setattr(
        permissions, "_plan_rule_possibly_active",
        lambda rule, now: permissions._rule_is_active(rule, now or datetime(2000, 1, 1, tzinfo=timezone.utc)),
    )


def _mutant_deny_ignores_window(monkeypatch):
    monkeypatch.setattr(permissions, "_plan_rule_certainly_active", lambda rule, now: True)


def _mutant_no_mode_probe(monkeypatch):
    monkeypatch.setattr(permissions, "_plan_mode_allows_without_rules", lambda *args, **kwargs: False)


def _mutant_unknown_operator_ignored(monkeypatch):
    monkeypatch.setattr(permissions, "_plan_policy_has_unknown_operator", lambda policy: False)


def _mutant_first_rule_only(monkeypatch):
    _wrap_plan(monkeypatch, lambda groups: groups[:1])


def _mutant_intersect_rules(monkeypatch):
    """Treat the rules as ANDed: only the smallest group's lookups survive."""
    def transform(groups):
        if len(groups) < 2:
            return groups
        return (min(groups, key=lambda group: sum(len(values) for option in group for _f, values in option)),)
    _wrap_plan(monkeypatch, transform)


def _mutant_raw_key(monkeypatch):
    def raw(records, field):
        built: dict[Any, list[int]] = {}
        for position, record in enumerate(records):
            value = record.get(field)
            if value is not None:
                built.setdefault(value, []).append(position)
        return built
    monkeypatch.setattr(object_records, "_build_field_buckets", raw)


MUTANTS = {
    "no_owner_fallback": (_mutant_no_owner_fallback, "forget that an owned row is allowed with no rule at all"),
    "owner_one_key": (_mutant_owner_one_key, "treat only owner_id (not user_id / created_by) as ownership"),
    "empty_string": (_mutant_empty_string, 'treat "" like a missing value ("" is ordinary: it matches an empty field)'),
    "in_scalar": (_mutant_in_scalar, "treat `in` with a scalar value as matching nothing (a scalar is a set of one)"),
    "tuple_as_scalar": (_mutant_tuple_as_scalar, "compare a set-valued $-variable as one string instead of as membership"),
    "ne_as_eq": (_mutant_ne_as_eq, "index `ne` as if it were `eq`"),
    "range_as_eq": (_mutant_range_as_eq, "index `gte` / `lte` as if they were `eq`"),
    "time_prune": (_mutant_time_prune, "prune rules by their time window without being told the check time"),
    "deny_ignores_window": (_mutant_deny_ignores_window, "let a deny rule with a time window short-circuit to zero rows"),
    "no_mode_probe": (_mutant_no_mode_probe, "ignore access modes that allow without any rule"),
    "unknown_operator_ignored": (_mutant_unknown_operator_ignored, "narrow a policy that holds an unknown operator (the engine's error is swallowed)"),
    "first_rule_only": (_mutant_first_rule_only, "stop at the first group, as the engine does per row"),
    "intersect_rules": (_mutant_intersect_rules, "treat the rules as ANDed (keep one group) instead of ORed"),
    "raw_key": (_mutant_raw_key, "index a field under its raw value instead of str(value)"),
}


@pytest.mark.parametrize("name", sorted(MUTANTS))
def test_each_deliberately_broken_planner_is_caught_by_the_differential(name, monkeypatch):
    """If this fails the differential above has a blind spot: the named bug
    would hide rows in production and every test in this file would still
    pass. Each mutant is a real mistake someone could make while editing
    the planner or the index."""
    apply, what = MUTANTS[name]
    apply(monkeypatch)

    stats = fuzz(MUTANT_BUDGET, FUZZ_SEED, stop_at_first=True)

    assert stats["mismatches"] == 1, f"NOT CAUGHT in {MUTANT_BUDGET} cases: {name}: {what}"
    # Even a broken planner can only hide rows or change an error: the real
    # engine still decides every row that is returned.
    assert stats["revealed"] == 0, f"{name} revealed a row the engine refuses"


def test_no_mutant_is_left_switched_on():
    """The mutants are monkeypatches; this is the control showing the
    unpatched planner is what the differential tests above ran against."""
    assert permissions.plan_row_filter.__module__ == "object_permissions"
    assert fuzz(600, FUZZ_SEED + 3)["mismatches"] == 0


# --- one named test per fallback rule -----------------------------------------

USER = permissions.PermissionSubject(user_id="u1")
OWN = permissions.PermissionRule.allow("registered", ["read"], collection="notes", row_filter={"owner_id": "$user_id"})


def plan(subject, policy, *, action="read", collection="notes", now=None):
    return permissions.plan_row_filter(subject, action, policy=policy, collection=collection, now=now)


def policy_of(*rules, mode="role_based", **extra):
    return permissions.PermissionPolicy(access_mode=mode, rules=tuple(rules), **extra)


def test_a_plain_owner_rule_is_planned_as_owner_lookups():
    """The shape 43 shipped rules have. The plan is the owner fallback (any
    of the three owner keys) plus the rule's own equality."""
    found = plan(USER, policy_of(OWN))

    assert found.groups == (
        (tuple((key, frozenset({"u1"})) for key in permissions.OWNER_KEYS),),
        ((("owner_id", frozenset({"u1"})),),),
    )
    assert found.fields() == frozenset(permissions.OWNER_KEYS)


def test_no_explicit_policy_is_not_planned():
    assert plan(USER, None).groups is None


def test_an_admin_is_not_planned():
    assert plan(permissions.PermissionSubject(user_id="a", roles=("admin",)), policy_of(OWN)).groups is None
    by_policy = policy_of(OWN, user_roles={"u1": ("superuser",)})
    assert plan(USER, by_policy).groups is None


@pytest.mark.parametrize("mode, subject", [
    ("public", permissions.PermissionSubject.anonymous()),
    ("registered", USER),
    ("subscription", permissions.PermissionSubject(user_id="u1", subscriptions=("pro",))),
])
def test_an_access_mode_that_allows_reads_without_rules_is_not_planned(mode, subject):
    assert plan(subject, policy_of(OWN, mode=mode)).groups is None


def test_an_access_mode_that_does_not_allow_the_action_is_still_planned():
    """`public` mode is read-only: an update is decided by the rules."""
    assert plan(USER, policy_of(OWN, mode="public"), action="update").groups is not None
    assert plan(permissions.PermissionSubject.anonymous(), policy_of(OWN, mode="registered")).groups is not None


def test_an_unfiltered_allow_rule_for_a_non_owner_principal_is_not_planned():
    everything = permissions.PermissionRule.allow("registered", ["read"], collection="notes")
    assert plan(USER, policy_of(OWN, everything)).groups is None
    # ...but only when it applies to this subject, action and collection.
    assert plan(permissions.PermissionSubject.anonymous(), policy_of(OWN, everything)).groups is not None
    assert plan(USER, policy_of(OWN, everything), action="delete").groups is not None
    assert plan(USER, policy_of(OWN, everything), collection="tasks").groups is not None


def test_an_unfiltered_owner_rule_is_planned_from_the_owner_keys():
    mine = permissions.PermissionRule.allow("owner", ["read"], collection="notes")
    found = plan(USER, policy_of(mine))
    assert found.groups is not None and found.fields() == frozenset(permissions.OWNER_KEYS)


@pytest.mark.parametrize("row_filter", [
    {"status": {"op": "ne", "value": "draft"}},
    {"n": {"op": "gte", "value": "2"}},
    {"when": [{"op": "gte", "value": "2026-01-01"}, {"op": "lt", "value": "2027-01-01"}]},
])
def test_a_rule_with_only_ne_or_range_conditions_is_not_planned(row_filter):
    rule = permissions.PermissionRule.allow("registered", ["read"], collection="notes", row_filter=row_filter)
    assert plan(USER, policy_of(OWN, rule)).groups is None


def test_one_equality_among_other_conditions_is_enough_to_plan_a_rule():
    rule = permissions.PermissionRule.allow(
        "registered", ["read"], collection="notes",
        row_filter={"status": {"op": "ne", "value": "draft"}, "is_public": "true"},
    )
    found = plan(USER, policy_of(rule))
    assert found.groups is not None and "is_public" in found.fields() and "status" not in found.fields()


def test_an_unknown_operator_anywhere_in_the_policy_is_not_planned():
    """The engine raises ValueError when a row reaches the condition. The
    same rows must reach it, so the whole policy falls back -- even when the
    bad rule is for another collection, another action and a deny."""
    elsewhere = permissions.PermissionRule.deny(
        "role:nobody", ["delete"], collection="tasks", row_filter={"status": {"op": "like", "value": "x"}}
    )
    assert plan(USER, policy_of(OWN, elsewhere)).groups is None


@pytest.mark.parametrize("subject", [
    permissions.PermissionSubject(user_id=7),
    permissions.PermissionSubject(user_id="u1", roles="admin"),
    permissions.PermissionSubject(user_id="u1", shared_records={"notes": "r1"}),
    {"user_id": "u1"},
])
def test_an_unrecognised_subject_shape_is_not_planned(subject):
    assert plan(subject, policy_of(OWN)).groups is None


@pytest.mark.parametrize("policy", [
    {"rules": []},
    permissions.PermissionPolicy(rules=({"effect": "allow"},)),
    permissions.PermissionPolicy(access_mode=None, rules=(OWN,)),
    permissions.PermissionPolicy(rules=(dataclasses.replace(OWN, row_filter=[("owner_id", "u1")]),)),
])
def test_an_unrecognised_policy_shape_is_not_planned(policy):
    assert plan(USER, policy).groups is None


def test_any_exception_while_planning_is_a_fallback_never_an_error(monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("planner bug")

    monkeypatch.setattr(permissions, "_plan_shape_problem", boom)

    found = plan(USER, policy_of(OWN))

    assert found.groups is None and "RuntimeError" in found.reason


def test_object_scoped_rules_never_plan_a_list():
    """A rule with an object_id cannot match a collection list (the list
    passes no object id), so it neither narrows nor forces a fallback."""
    scoped = permissions.PermissionRule.allow("registered", ["read"], collection="notes", object_id="obj1")
    assert plan(USER, policy_of(OWN, scoped)).groups is not None


def test_time_windowed_rules_are_exact_when_now_is_pinned_and_conservative_when_it_is_not():
    """An expired allow rule, an expired unfiltered deny and a not-yet-valid
    unfiltered allow. Told the check time, the planner prunes exactly as
    the engine will. Not told it, an allow rule that MAY be active widens
    the plan (here: to all rows), and a windowed deny never short-circuits."""
    expired_allow = permissions.PermissionRule.allow(
        "registered", ["read"], collection="notes", expires_at="2026-01-01T00:00:00Z")
    expired_deny = permissions.PermissionRule.deny(
        "registered", ["read"], collection="notes", expires_at="2026-01-01T00:00:00Z")
    live_deny = permissions.PermissionRule.deny(
        "registered", ["read"], collection="notes", expires_at="2027-01-01T00:00:00Z")

    assert plan(USER, policy_of(OWN, expired_allow), now=T0).groups is not None
    assert plan(USER, policy_of(OWN, expired_allow), now=None).groups is None
    assert plan(USER, policy_of(OWN, expired_deny), now=T0).groups not in (None, ())
    assert plan(USER, policy_of(OWN, live_deny), now=T0).groups == ()
    assert plan(USER, policy_of(OWN, live_deny), now=None).groups not in (None, ())
    never = dataclasses.replace(expired_allow, expires_at="not a time")
    assert plan(USER, policy_of(OWN, never), now=None).groups is not None    # unparseable: inactive at every instant


def test_an_unfiltered_deny_that_matches_the_subject_plans_zero_rows():
    deny = permissions.PermissionRule.deny("registered", ["read"], collection="notes")
    assert plan(USER, policy_of(deny, OWN)).groups == ()
    # a deny with a row filter, or for the owner principal, depends on the row: it never narrows
    filtered = permissions.PermissionRule.deny("registered", ["read"], collection="notes", row_filter={"status": "x"})
    owner = permissions.PermissionRule.deny("owner", ["read"], collection="notes")
    assert plan(USER, policy_of(filtered, owner, OWN)).groups not in (None, ())


def test_deny_rules_never_narrow_and_an_admin_beats_an_unfiltered_deny():
    deny = permissions.PermissionRule.deny("public", ["read"], collection="notes")
    admin = permissions.PermissionSubject(user_id="a", roles=("admin",))
    assert plan(admin, policy_of(deny, OWN)).groups is None
    records = [{"id": "1", "owner_id": "a"}]
    assert visible_slow(records, admin, "read", policy=policy_of(deny, OWN), collection="notes", now=T0) == [0]


# --- candidate_positions: the plan against the index ----------------------------


def test_a_field_the_index_refuses_makes_the_rule_fall_back_unless_another_condition_is_indexable():
    """`store: extra` fields live inside a JSON column: the row the engine
    sees has them surfaced, the cached row does not, so the index refuses
    them (returns None). A rule whose every lookup is refused cannot be
    narrowed -> all rows; a rule with one other equality still can."""
    records = [{"id": "1", "kind": "a", "team": "red"}, {"id": "2", "kind": "b", "team": "red"}]
    real = buckets_for(records)

    def refusing(field):
        return None if field == "team" else real(field)

    only_team = (((("team", frozenset({"red"})),),),)
    team_or_kind = (((("team", frozenset({"red"})),), (("kind", frozenset({"a"})),)),)

    assert object_records.candidate_positions(only_team, real) == [0, 1]
    assert object_records.candidate_positions(only_team, refusing) is None
    assert object_records.candidate_positions(team_or_kind, refusing) == [0]


def test_candidate_positions_take_the_smallest_option_per_rule_and_the_union_across_rules():
    records = [
        {"id": "1", "owner_id": "u1", "is_public": "true"},
        {"id": "2", "owner_id": "u2", "is_public": "true"},
        {"id": "3", "owner_id": "u1", "is_public": "false"},
        {"id": "4", "owner_id": "u3", "is_public": "false"},
    ]
    lookups = buckets_for(records)
    one_rule_two_conditions = (((("is_public", frozenset({"true"})),), (("owner_id", frozenset({"u3"})),)),)
    two_rules = (((("owner_id", frozenset({"u3"})),),), ((("id", frozenset({"1", "nope"})),),))

    assert object_records.candidate_positions(one_rule_two_conditions, lookups) == [3]
    assert object_records.candidate_positions(two_rules, lookups) == [0, 3]
    assert object_records.candidate_positions((), lookups) == []
