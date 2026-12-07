"""evaluate_permission: the same decisions as before, now with a trace.

Step 1 of the DRON combining work (AskRobots 56d98efe) promises NO behaviour
change. `check_permission` and `evaluate_permission` both call the one
engine, `_evaluate`: check_permission hands it no lists, so no trace is
built; evaluate_permission(trace=True) hands it lists to record into, at
the branches that already decide. These tests hold that promise in two ways.

1. EQUIVALENCE. tests/frozen/object_permissions_f88e2cc.py is the whole
   engine module as it stood at f88e2cc, loaded here as a SEPARATE module
   with its own matcher and helpers (an earlier version of this test copied
   only check_permission and called the live helpers, so a regression
   inside the live matcher would have changed both sides and passed). Every
   case compares its whole decision (allowed, reason, code, status, row
   filter, fields, denied fields) -- or the exception it raised -- with
   `check_permission` and with `evaluate_permission(trace=True)`.
   The cases: every rule shipped in packages/*/permissions/, in shipped
   order, for a grid of subjects, actions and records under each access
   mode; hand-written policies for the corners (deny, row filters, field
   lists, owner fallback and its opt-out, time windows, not_applied allows,
   admin roles, every principal); and seeded random policies over all of
   it. If someone changes the engine on purpose, the frozen module is what
   they are changing it FROM: replace it in the same commit, and say so.

2. TRACE. The trace names the deciding rule by a stable id that survives
   reordering and additions elsewhere in the policy, lists why the rules a
   step passed over did not apply, and carries no record data.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

import pytest

import object_permissions as permissions
from object_permissions import (
    PermissionDecision,
    PermissionPolicy,
    PermissionRule,
    PermissionSubject,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)


# --- the frozen reference: the engine module at f88e2cc --------------------------

FROZEN_PATH = Path(__file__).resolve().parent / "frozen" / "object_permissions_f88e2cc.py"


FROZEN_NAME = "object_permissions_f88e2cc"


def _load_frozen():
    """The importlib recipe for loading a file as a module, in full.

    The module is registered in sys.modules BEFORE it runs: its dataclasses
    have string annotations (`from __future__ import annotations`), and on
    Python 3.12 and 3.14 @dataclass looks the defining module up there while
    building the class (dataclasses._is_type), so an unregistered module
    fails at import with "'NoneType' object has no attribute '__dict__'".
    3.15 does not look, which is how the first version passed locally and
    failed the gate.

    It stays registered. typing.get_type_hints, pickling and copying of its
    objects, and anything else that resolves `cls.__module__` later need the
    entry too; removing it would move the same failure to whichever of those
    runs first. The name is the file's own, never "object_permissions", so
    the live module is neither replaced nor shadowed (the guard test below
    checks they stay two modules).
    """
    existing = sys.modules.get(FROZEN_NAME)
    if existing is not None and getattr(existing, "__file__", None) == str(FROZEN_PATH):
        return existing
    spec = importlib.util.spec_from_file_location(FROZEN_NAME, FROZEN_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[FROZEN_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(FROZEN_NAME, None)
        raise
    return module


frozen = _load_frozen()


def _same_fields(cls, value):
    return cls(**{f.name: getattr(value, f.name) for f in dataclasses.fields(value)})


def _frozen_rule(rule):
    # `broken` (a stored require read strictly) came after f88e2cc, and only
    # a require carries it, which the frozen engine never judges.
    values = {f.name: getattr(rule, f.name) for f in dataclasses.fields(rule)}
    assert values.pop("broken") == frozenset(), "the frozen engine judges no broken require"
    return frozen.PermissionRule(**values)


_FROZEN_POLICIES: dict[int, tuple[Any, Any]] = {}


def _to_frozen_policy(policy: PermissionPolicy | None):
    """The same policy as the frozen module's own objects (not_applied
    included, which the policy file never carries). Cached per policy object:
    the grids reuse one policy for thousands of cases."""
    if policy is None:
        return None
    hit = _FROZEN_POLICIES.get(id(policy))
    if hit is not None and hit[0] is policy:
        return hit[1]
    # Every field is copied, so a field added to PermissionPolicy later cannot
    # be left at its default on the frozen side and hide a difference; the
    # frozen class must have the same fields, or construction fails loudly.
    values = {f.name: getattr(policy, f.name) for f in dataclasses.fields(policy)}
    # `combining` (DRON A1) came after f88e2cc. Only a policy without it is
    # the frozen engine's to judge: absent is legacy, which is what the
    # frozen engine is. Anything else fails here, loudly, as a new field would.
    assert values.pop("combining") is None, "the frozen engine judges only policies without combining"
    values["rules"] = tuple(_frozen_rule(rule) for rule in policy.rules)
    converted = frozen.PermissionPolicy(**values)
    _FROZEN_POLICIES[id(policy)] = (policy, converted)
    return converted


def _frozen_check_permission(subject, action, *, policy=None, collection=None, object_id=None,
                             record=None, now=None) -> PermissionDecision:
    """check_permission at f88e2cc, through its own module, untouched; the
    answer is converted back to today's PermissionDecision so the two
    compare whole. The one difference since then is accepted by the
    comparison, narrowly: owner_deferral."""
    decision = frozen.check_permission(
        _same_fields(frozen.PermissionSubject, subject) if subject is not None else None,
        action, policy=_to_frozen_policy(policy), collection=collection, object_id=object_id,
        record=record, now=now)
    return _same_fields(PermissionDecision, decision)


def owner_deferral(subject, action, *, policy, collection=None, object_id=None, record=None,
                   now=None, live) -> bool:
    """Is ``live`` the ONE INTENDED DIFFERENCE since f88e2cc
    (object_permissions._owner_rule_waits_for_row, the DRON A5
    prerequisite)? Under legacy, asked about a collection with no record
    and no object, by a signed-in subject, for anything but create, an
    UNFILTERED `owner` allow lets the question through to the per-row check,
    where f88e2cc refused it (or granted it by a later rule, whose reason
    and handed-back filter it then gave; each row is asked again either
    way). The comparison accepts exactly that rule's grant and nothing else: a row-filtered `owner`
    allow (which under legacy would loosen, security review MED-1), a
    question with a record or an object, a create or an anonymous subject
    all have to decide as f88e2cc did. (The frozen engine used to be handed
    every `owner` allow as `registered`, which hid MED-1: a filtered
    `registered` allow defers too.)"""
    if not (record is None and object_id is None and collection is not None
            and str(action).lower() != permissions.CREATE and subject is not None
            and subject.is_authenticated and policy is not None
            and not permissions.decides_dron_1(policy) and live.allowed):
        return False
    trace = permissions.evaluate_permission(subject, action, policy=policy, collection=collection,
                                            record=None, now=now, trace=True).trace
    deciding = [step for step in trace.steps if step.step == "allow" and step.outcome == "allowed"]
    if trace.decided_by != "allow" or len(deciding) != 1 or deciding[0].rule_index is None:
        return False
    rule = policy.rules[deciding[0].rule_index]
    return (rule.effect == "allow" and rule.principal == "owner" and not rule.row_filter
            and rule.object_id is None and rule.collection in (None, collection)
            and ("*" in rule.actions or str(action).lower() in rule.actions)
            and live == PermissionDecision.allow(rule.reason or "owner rule", fields=rule.fields,
                                                 denied_fields=rule.denied_fields))


def test_the_reference_is_a_separate_module_from_the_live_engine():
    """If it were the live module, a matcher regression would change both
    sides of every comparison and pass."""
    assert frozen is not permissions
    assert frozen._matching_rule is not permissions._matching_rule
    assert not hasattr(frozen, "evaluate_permission")
    # Registered under its own name (dataclasses on 3.12/3.14 need that), and
    # the live engine's name still points at the live engine.
    assert sys.modules[FROZEN_NAME] is frozen
    assert sys.modules["object_permissions"] is permissions
    assert frozen.PermissionRule.__module__ == FROZEN_NAME


# --- the comparison -------------------------------------------------------------

def _outcome(fn, *args, **kwargs) -> tuple:
    try:
        return ("ok", fn(*args, **kwargs))
    except Exception as exc:  # the engine raises on, e.g., an unknown operator
        return ("raised", type(exc).__name__, str(exc))


class Tally:
    def __init__(self) -> None:
        self.cases = 0
        self.allowed = 0
        self.raised = 0
        self.deferred = 0  # owner_deferral: the one accepted difference
        self.mismatches: list[str] = []

    def compare(self, subject, action, *, policy, collection=None, object_id=None, record=None, now=NOW):
        kwargs = dict(policy=policy, collection=collection, object_id=object_id, record=record, now=now)
        old = _outcome(_frozen_check_permission, subject, action, **kwargs)
        new = _outcome(permissions.check_permission, subject, action, **kwargs)
        traced = _outcome(permissions.evaluate_permission, subject, action, trace=True, **kwargs)
        self.cases += 1
        if old[0] == "raised":
            self.raised += 1
            same = new == old and traced == old
        else:
            decision = old[1]
            if new[0] == "ok" and new[1] != decision and owner_deferral(
                    subject, action, live=new[1], **kwargs):
                self.deferred += 1
                decision = new[1]
            self.allowed += decision.allowed
            same = new == ("ok", decision) and traced[0] == "ok" and traced[1].decision == decision
            if same:
                trace = traced[1].trace
                same = (
                    trace.effect == ("allow" if decision.allowed else "deny")
                    and trace.reason == decision.reason
                    and trace.code == decision.code
                    and trace.http_status == decision.http_status
                    and trace.fields == (tuple(sorted(decision.fields)) if decision.fields is not None else None)
                    and trace.denied_fields == tuple(sorted(decision.denied_fields))
                    # Exactly one step decided, and it is the one named.
                    and [step.step for step in trace.steps if step.outcome != "passed"] == [trace.decided_by]
                    and {step.outcome for step in trace.steps if step.outcome != "passed"}
                    == {"allowed" if decision.allowed else "refused"}
                )
        if not same and len(self.mismatches) < 5:
            self.mismatches.append(
                f"{subject!r} {action!r} {collection!r} {object_id!r} {record!r}\n"
                f"  old    {old!r}\n  new    {new!r}\n  traced {traced!r}")


# --- every shipped rule -----------------------------------------------------------

def shipped_rules() -> list[PermissionRule]:
    rules: list[PermissionRule] = []
    for path in sorted((ROOT / "packages").glob("*/permissions/*.json")):
        payload = json.loads(path.read_text())
        package = path.relative_to(ROOT / "packages").parts[0]
        for raw in payload.get("rules", []):
            rules.append(permissions.rule_from_dict({**raw, "package": package}))
    return rules


def _subjects(rules: list[PermissionRule]) -> list[PermissionSubject | None]:
    """Every principal the rules name, and the subject shapes the filters
    read: anonymous, signed in, with an account, with project grants, with
    record shares, holding each role (and two at once), and an admin."""
    roles = sorted({r.principal.removeprefix("role:") for r in rules if r.principal.startswith("role:")})
    subjects: list[PermissionSubject | None] = [
        None,
        PermissionSubject(),
        PermissionSubject(user_id="u1"),
        PermissionSubject(user_id="u2", account_id="acme", subscriptions=("pro",)),
        PermissionSubject(user_id="u1").with_projects(["p1"], ["p1"], ["p1"]),
        PermissionSubject(user_id="u1").with_projects(["p1"], [], []).with_shares({}, {}),
    ]
    subjects += [PermissionSubject(user_id="u3", roles=(role,)) for role in roles]
    if len(roles) >= 2:
        subjects.append(PermissionSubject(user_id="u3", roles=(roles[0], roles[-1])))
    for principal in sorted({r.principal for r in rules}):
        kind, _, value = principal.partition(":")
        if kind == "user":
            subjects.append(PermissionSubject(user_id=value))
        elif kind == "account":
            subjects.append(PermissionSubject(user_id="u4", account_id=value))
        elif kind == "subscription":
            subjects.append(PermissionSubject(user_id="u4", subscriptions=(value,)))
    return subjects


def _records(rules: list[PermissionRule], collection: str) -> list[dict[str, Any] | None]:
    """No record (the collection question), the caller's own row, someone
    else's, an empty row, and rows built from every literal the collection's
    filters name -- matched and missed."""
    fields = sorted({k for r in rules if r.collection == collection for k in r.row_filter})
    literals = sorted({json.dumps(v) for r in rules if r.collection == collection for v in r.row_filter.values()})
    other = {"id": "r2", "owner_id": "u9", "project_id": "p9", "status": "draft", "is_public": "false"}
    records: list[dict[str, Any] | None] = [
        None,
        {},
        {"id": "r1", "owner_id": "u1", "user_id": "u1", "project_id": "p1", "status": "approved",
         "is_public": "true"},
        other,
        {"id": "s1", "created_by": "u3", "assigned_to": "u3", "granted_by": "u1", "status": "published"},
    ]
    for field in fields:
        for literal in literals:
            value = json.loads(literal)
            if isinstance(value, str):
                records.append({**other, field: value})
    return records


ACTIONS = ("read", "create", "update", "delete", "execute", "share", "Read")


def _shipped_grid(tally: Tally, rules: list[PermissionRule], modes: tuple[str, ...]) -> None:
    subjects = _subjects(rules)
    collections = sorted({r.collection for r in rules if r.collection})
    objects = sorted({r.object_id for r in rules if r.object_id})
    for mode in modes:
        # Every subject and action under role_based, the shipped default; the
        # other modes only change the access-mode step and the fallback's
        # system-object read, so a smaller cross-section covers them.
        mode_subjects = subjects if mode == "role_based" else subjects[:6]
        mode_actions = ACTIONS if mode == "role_based" else ("read", "update", "create")
        for collection in collections:
            # The rules that can apply to a collection question are this
            # collection's and the resource-less ones; the rest never match
            # (_resource_matches), so a policy of just these decides the
            # same -- and is fast enough to try every subject and record.
            subset = tuple(r for r in rules if r.collection in (collection, None) and r.object_id is None)
            policy = PermissionPolicy(access_mode=mode, rules=subset)
            for record in _records(rules, collection):
                for subject in mode_subjects:
                    for action in mode_actions:
                        tally.compare(subject, action, policy=policy, collection=collection, record=record)
        if mode not in ("role_based", "private"):
            continue
        whole = PermissionPolicy(access_mode=mode, rules=tuple(rules))
        for object_id in objects + ["u_1_notes", "u_2_notes", "not_a_rule_object"]:
            for subject in subjects[:6]:
                for action in ("read", "execute", "update"):
                    tally.compare(subject, action, policy=whole, object_id=object_id,
                                  collection=object_id.split("_", 1)[0])
        # And the whole policy, in shipped order, for the collection question
        # and an own/other row: the case where unrelated rules sit between.
        for collection in collections:
            for record in (None, {"id": "r1", "owner_id": "u1"}, {"id": "r2", "owner_id": "u9"}):
                for subject in subjects[:4]:
                    tally.compare(subject, "read", policy=whole, collection=collection, record=record)
                    tally.compare(subject, "update", policy=whole, collection=collection, record=record)


def test_every_shipped_rule_decides_identically_through_evaluate_and_the_frozen_engine():
    """The rules real boxes run. A difference here is a behaviour change on
    every installed box, which step 1 promised not to make."""
    rules = shipped_rules()
    assert len(rules) >= 400, "packages/*/permissions/*.json no longer found: this test would be vacuous"
    tally = Tally()
    _shipped_grid(tally, rules, ("role_based", "private", "public", "registered", "subscription"))
    assert not tally.mismatches, "\n".join(tally.mismatches)
    assert tally.cases > 100_000, tally.cases
    assert 0 < tally.allowed < tally.cases
    print(f"shipped: {tally.cases} cases, {tally.allowed} allowed")


# --- hand-written corners ---------------------------------------------------------

LATER = (NOW + timedelta(days=1)).isoformat()
EARLIER = (NOW - timedelta(days=1)).isoformat()


def _corner_policies() -> list[PermissionPolicy]:
    own = {"owner_id": "$user_id"}
    rules = [
        PermissionRule.allow("registered", ["read"], collection="notes", row_filter=own,
                             fields=["id", "title"], reason="own notes, two fields"),
        PermissionRule.allow("role:support", ["read", "update"], collection="notes",
                             denied_fields=["salary"], reason="support"),
        PermissionRule.allow("role:support", ["read"], collection="notes", fields=["id"]),
        PermissionRule.deny("registered", ["read"], collection="notes",
                            row_filter={"status": "secret"}, reason="secret notes"),
        PermissionRule.deny("owner", ["delete"], collection="notes", reason="owners may not delete"),
        PermissionRule.deny("user:u2", ["*"], collection="notes"),
        PermissionRule(effect="deny", principal="owner_fallback", actions=frozenset({"update"}),
                       collection="ledger", reason="ledger rows do not change"),
        PermissionRule(effect="deny", principal="owner_fallback", actions=frozenset({"delete"}),
                       collection="ledger", row_filter={"status": "posted"}),
        PermissionRule.allow("owner", ["read"], collection="ledger"),
        PermissionRule.allow("account:acme", ["read", "create"], collection="ledger",
                             row_filter={"account_id": "$account_id"}),
        PermissionRule.allow("subscription:pro", ["read"], collection="reports"),
        PermissionRule.allow("public", ["read"], collection="pages", row_filter={"is_public": "true"}),
        PermissionRule.allow("registered", ["read"], collection="pages", valid_from=LATER,
                             reason="not yet"),
        PermissionRule.allow("registered", ["update"], collection="pages", expires_at=EARLIER,
                             reason="expired"),
        PermissionRule.allow("registered", ["delete"], collection="pages", valid_from=EARLIER,
                             expires_at=LATER, reason="in window"),
        PermissionRule.deny("public", ["read"], collection="pages", valid_from="not a time"),
        PermissionRule.allow("registered", ["read"], collection="projects",
                             row_filter={"project_id": "$accessible_projects"}),
        PermissionRule.allow("registered", ["update"], collection="projects",
                             row_filter={"project_id": "$writable_projects"}),
        PermissionRule.allow("registered", ["read"], collection="tasks",
                             row_filter={"id": "$shared_records"}),
        PermissionRule.allow("registered", ["read"], collection="tasks",
                             row_filter={"n": {"op": "gte", "value": "5"}}),
        PermissionRule.deny("registered", ["update"], collection="tasks",
                            row_filter={"n": {"op": "lt", "value": "0"}}),
        PermissionRule.allow("role:editor", ["read", "update"], object_id="report_daily"),
        PermissionRule.allow("registered", ["execute"]),
        PermissionRule.allow("role:auditor", ["read"], collection="notes", reason="auditor"),
    ]
    widened = dataclasses.replace(
        PermissionRule.allow("registered", ["read", "update"], collection="notes", reason="widened"),
        not_applied=True)
    widened_deny = dataclasses.replace(
        PermissionRule.deny("role:auditor", ["read"], collection="notes", reason="still applied"),
        not_applied=True)
    with_flags = [widened, widened_deny, *rules]
    policies = []
    for mode in sorted(permissions.ACCESS_MODES) + ["ROLE_BASED", "bogus"]:
        policies.append(PermissionPolicy(access_mode=mode, rules=tuple(with_flags)))
        if mode in ("role_based", "private", "public"):
            policies.append(PermissionPolicy(access_mode=mode, rules=tuple(reversed(with_flags))))
    policies.append(PermissionPolicy(access_mode="role_based", rules=tuple(with_flags),
                                     user_roles={"u1": ("support",), "u5": ("boss",)},
                                     admin_roles=("boss",)))
    policies.append(PermissionPolicy(access_mode="role_based", rules=tuple(with_flags), admin_roles=()))
    policies.append(PermissionPolicy(access_mode="role_based", rules=(
        PermissionRule.allow("registered", ["read"], collection="notes",
                             row_filter={"n": {"op": "like", "value": "x"}}),)))  # raises per row
    return policies


CORNER_SUBJECTS = [
    None,
    PermissionSubject(),
    PermissionSubject(user_id="u1"),
    PermissionSubject(user_id="u2"),
    PermissionSubject(user_id="u5"),
    PermissionSubject(user_id="u1", roles=("support",)),
    PermissionSubject(user_id="u3", roles=("auditor", "support")),
    PermissionSubject(user_id="u3", roles=("editor",)),
    PermissionSubject(user_id="u3", roles=("admin",)),
    PermissionSubject(user_id="u3", account_id="acme", subscriptions=("pro",)),
    PermissionSubject(user_id="u1").with_projects(["p1"], ["p1"], ["p2"]).with_shares({"tasks": ["t1"]}),
]
CORNER_RECORDS = [
    None,
    {},
    {"id": "n1", "owner_id": "u1", "status": "open", "salary": "A", "title": "t"},
    {"id": "n2", "owner_id": "u2", "status": "secret"},
    {"id": "n3", "user_id": "u3", "status": "posted", "account_id": "acme"},
    {"id": "t1", "created_by": "u1", "project_id": "p1", "n": "7", "is_public": "true"},
    {"id": "t2", "project_id": "p2", "n": "-1", "is_public": "false"},
    {"id": "t3", "n": "x", "owner_id": None},
]
CORNER_TARGETS = [
    ("notes", None), ("ledger", None), ("reports", None), ("pages", None), ("projects", None),
    ("tasks", None), (None, "report_daily"), (None, "u_1_notes"), (None, "u_3_notes"),
    ("report", "report_daily"), (None, None), ("unruled", None),
]
CORNER_TIMES = [NOW, NOW - timedelta(days=3), NOW + timedelta(days=3)]


def test_hand_written_corner_policies_decide_identically():
    """Each feature the combining order touches, under every access mode,
    in both rule orders, at times before, inside and after the windows."""
    tally = Tally()
    for policy in _corner_policies() + [None]:
        for subject in CORNER_SUBJECTS:
            for collection, object_id in CORNER_TARGETS:
                # Only the pages rules carry time windows: try every time there.
                times = CORNER_TIMES if collection == "pages" else CORNER_TIMES[:1]
                for record in CORNER_RECORDS:
                    for action in ("read", "update", "delete", "create", "execute", "UPDATE"):
                        for now in times:
                            tally.compare(subject, action, policy=policy, collection=collection,
                                          object_id=object_id, record=record, now=now)
    assert not tally.mismatches, "\n".join(tally.mismatches)
    assert tally.raised > 0 and tally.allowed > 0, (tally.raised, tally.allowed)
    print(f"corners: {tally.cases} cases, {tally.allowed} allowed, {tally.raised} raised")


# --- seeded random policies -------------------------------------------------------

POOL = ["u1", "u2", "acme", "p1", "t1", "true", "open", ""]
VARIABLES = sorted(permissions.FILTER_VARIABLES)
FIELDS = ["owner_id", "user_id", "status", "project_id", "id", "n"]


def _random_rule(rng: random.Random) -> PermissionRule:
    effect = rng.choice(["allow", "allow", "deny"])
    principal = rng.choice(["public", "registered", "owner", "role:a", "role:b", "user:u1",
                            "account:acme", "subscription:pro", "nobody"]
                           + (["owner_fallback"] if effect == "deny" else []))
    row_filter = {}
    for field in rng.sample(FIELDS, rng.choice([0, 0, 1, 2])):
        roll = rng.random()
        if roll < 0.5:
            row_filter[field] = rng.choice(POOL + VARIABLES)
        else:
            row_filter[field] = {"op": rng.choice(["eq", "ne", "in", "gte", "lt"]),
                                 "value": rng.choice([rng.choice(POOL), rng.sample(POOL, 2), "$user_id", "5"])}
    is_allow = effect == "allow"
    rule = PermissionRule(
        effect=effect,
        actions=frozenset({"*"}) if rng.random() < 0.1 else frozenset(rng.sample(
            ["read", "update", "delete", "create", "execute"], rng.randint(1, 3))),
        principal=principal,
        collection=rng.choice([None, "notes", "notes", "tasks"]),
        object_id=None if rng.random() < 0.9 else rng.choice(["obj1", "u_1_x"]),
        row_filter=row_filter,
        fields=frozenset(rng.sample(FIELDS, 2)) if is_allow and rng.random() < 0.3 else None,
        denied_fields=frozenset(rng.sample(FIELDS, 1)) if is_allow and rng.random() < 0.2 else frozenset(),
        valid_from=None if rng.random() < 0.85 else rng.choice([EARLIER, LATER, "junk"]),
        expires_at=None if rng.random() < 0.85 else rng.choice([EARLIER, LATER]),
        reason=rng.choice(["", "r"]),
    )
    if rng.random() < 0.1:
        rule = dataclasses.replace(rule, not_applied=True)
    return rule


def _random_subject(rng: random.Random) -> PermissionSubject | None:
    if rng.random() < 0.1:
        return None
    return PermissionSubject(
        user_id=rng.choice([None, "u1", "u2", "u3"]),
        account_id=rng.choice([None, "acme"]),
        roles=tuple(rng.sample(["a", "b", "admin"], rng.choice([0, 0, 1, 2]))),
        subscriptions=tuple(rng.sample(["pro"], rng.choice([0, 1]))),
    ).with_projects(rng.sample(["p1", "p2"], rng.randint(0, 2))).with_shares(
        {"notes": ("t1",)} if rng.random() < 0.3 else {})


def test_seeded_random_policies_decide_identically():
    rng = random.Random(20261206)
    tally = Tally()
    for _ in range(600):
        policy = PermissionPolicy(
            access_mode=rng.choice(["role_based", "role_based", "private", "public", "registered", "subscription"]),
            rules=tuple(_random_rule(rng) for _ in range(rng.randint(0, 8))),
            user_roles={"u2": ("a",)} if rng.random() < 0.3 else {},
            admin_roles=rng.choice([("admin", "superuser"), ()]),
        )
        for _ in range(40):
            record = None if rng.random() < 0.25 else {
                f: rng.choice(POOL) for f in rng.sample(FIELDS, rng.randint(0, len(FIELDS)))}
            collection, object_id = rng.choice([("notes", None), ("tasks", None), (None, "obj1"),
                                                (None, "u_1_x"), (None, None)])
            tally.compare(_random_subject(rng), rng.choice(["read", "update", "delete", "create", "execute"]),
                          policy=policy, collection=collection, object_id=object_id, record=record,
                          now=rng.choice(CORNER_TIMES))
    assert not tally.mismatches, "\n".join(tally.mismatches)
    assert tally.allowed > 0
    assert tally.deferred > 0, "no unfiltered owner rule deferred: the accepted difference went unexercised"
    print(f"random: {tally.cases} cases, {tally.allowed} allowed, {tally.raised} raised, "
          f"{tally.deferred} owner deferrals")


def test_a_filtered_owner_rule_decides_the_collection_question_as_f88e2cc_did_under_legacy():
    """Security review of A5, MED-1: letting a row-filtered owner allow
    through the record-less gate let the owner fallback grant the rows the
    filter excludes. Under legacy it must decide as before the change; the
    accepted difference covers the unfiltered rule only."""
    filtered = PermissionRule.allow("owner", ["read", "update"], collection="notes",
                                    row_filter={"content": "draft"}, reason="drafts")
    plain = PermissionRule.allow("owner", ["read", "update"], collection="notes", reason="own")
    ann = PermissionSubject(user_id="ann")
    tally = Tally()
    for rule in (filtered, plain):
        policy = PermissionPolicy(access_mode="role_based", rules=(rule,))
        for action in ("read", "update", "delete", "create"):
            for record in (None, {"id": "n1", "owner_id": "ann", "content": "final"},
                           {"id": "n2", "owner_id": "ann", "content": "draft"}):
                tally.compare(ann, action, policy=policy, collection="notes", record=record)
    assert not tally.mismatches, "\n".join(tally.mismatches)
    assert tally.deferred == 2  # the unfiltered rule, read and update
    legacy = PermissionPolicy(access_mode="role_based", rules=(filtered,))
    assert not permissions.check_permission(ann, "update", policy=legacy, collection="notes").allowed
    dron = dataclasses.replace(legacy, combining="dron-1")
    assert permissions.check_permission(ann, "update", policy=dron, collection="notes").allowed
    assert not permissions.check_permission(ann, "update", policy=dron, collection="notes",
                                            record={"id": "n1", "owner_id": "ann", "content": "final"}).allowed


# --- the trace ----------------------------------------------------------------------

def _support_policy(*extra: PermissionRule, reverse: bool = False) -> PermissionPolicy:
    rules = [
        PermissionRule.allow("registered", ["read"], collection="tickets",
                             row_filter={"owner_id": "$user_id"}, reason="own tickets"),
        PermissionRule.allow("role:support", ["read"], collection="tickets",
                             fields=["id", "title", "owner_id"], reason="support reads tickets"),
        PermissionRule.deny("registered", ["read"], collection="tickets",
                            row_filter={"status": "sealed"}, reason="sealed"),
        PermissionRule.allow("public", ["read"], collection="pages"),
        *extra,
    ]
    return PermissionPolicy(rules=tuple(reversed(rules) if reverse else rules))


SAM = PermissionSubject(user_id="sam", roles=("support",))
ANN_TICKET = {"id": "t1", "owner_id": "ann", "status": "open", "title": "Printer on fire"}


def _trace(subject, action, policy, **kwargs):
    evaluation = permissions.evaluate_permission(subject, action, policy=policy, now=NOW, **kwargs)
    assert evaluation.trace is not None
    return evaluation


def test_the_trace_names_the_deciding_rule_by_its_stable_id_and_position():
    policy = _support_policy()
    evaluation = _trace(SAM, "read", policy, collection="tickets", record=ANN_TICKET)
    deciding = policy.rules[1]
    trace = evaluation.trace
    assert evaluation.decision.allowed and trace.effect == "allow"
    assert trace.decided_by == "allow"
    assert trace.rule_id == permissions.rule_id(deciding)
    assert trace.fields == ("id", "owner_id", "title") and trace.denied_fields == ()
    assert trace.reason == "support reads tickets"
    assert [step.step for step in trace.steps] == ["admin", "deny", "access_mode", "allow"]
    allow_step = trace.steps[-1]
    assert (allow_step.outcome, allow_step.rule_id, allow_step.rule_index) == ("allowed", trace.rule_id, 1)
    # The own-tickets rule came first and was passed over for its filter.
    assert allow_step.misses == (permissions.RuleMiss(permissions.rule_id(policy.rules[0]), 0, "row_filter"),)
    # The pages rule after the deciding one was never consulted.
    assert allow_step.unrelated == 0
    deny_step = trace.steps[1]
    assert deny_step.outcome == "passed"
    assert deny_step.misses == (permissions.RuleMiss(permissions.rule_id(policy.rules[2]), 2, "row_filter"),)


def test_a_step_that_decided_nothing_says_why_each_rule_was_passed_over():
    """Bob is neither support nor the owner: every allow rule was consulted.
    The ones about this action and collection are listed with the first test
    they failed; the one about another collection is only counted."""
    policy = _support_policy()
    bob = PermissionSubject(user_id="bob")
    trace = _trace(bob, "read", policy, collection="tickets", record=ANN_TICKET).trace
    assert trace.effect == "deny" and trace.decided_by == "access_mode"
    allow_step = [s for s in trace.steps if s.step == "allow"][0]
    assert allow_step.outcome == "passed" and allow_step.rule_id is None
    assert [(m.index, m.why) for m in allow_step.misses] == [(0, "row_filter"), (1, "principal")]
    assert allow_step.unrelated == 1


def test_a_deny_is_named_as_the_deciding_rule():
    policy = _support_policy()
    evaluation = _trace(SAM, "read", policy, collection="tickets", record={**ANN_TICKET, "status": "sealed"})
    assert not evaluation.decision.allowed
    assert evaluation.trace.decided_by == "deny"
    assert evaluation.trace.rule_id == permissions.rule_id(policy.rules[2])
    assert evaluation.trace.steps[-1].rule_index == 2


def test_the_collection_question_says_a_filtered_deny_waits_for_the_row():
    policy = _support_policy()
    trace = _trace(SAM, "read", policy, collection="tickets").trace
    assert trace.steps[1].misses[0].why == "row_filter_needs_record"
    # And an allow's filter is handed back rather than judged.
    plain = PermissionSubject(user_id="ann")
    trace = _trace(plain, "read", policy, collection="tickets").trace
    assert trace.rule_id == permissions.rule_id(policy.rules[0])
    assert "handed back" in trace.steps[-1].detail


def test_reordering_unrelated_rules_does_not_change_any_rule_id():
    forward = _support_policy()
    backward = _support_policy(reverse=True)
    assert {permissions.rule_id(r) for r in forward.rules} == {permissions.rule_id(r) for r in backward.rules}
    a = _trace(SAM, "read", forward, collection="tickets", record=ANN_TICKET).trace
    b = _trace(SAM, "read", backward, collection="tickets", record=ANN_TICKET).trace
    assert a.rule_id == b.rule_id
    # The position is NOT stable, which is why a step carries both.
    assert a.steps[-1].rule_index != b.steps[-1].rule_index


def test_adding_a_rule_does_not_change_the_other_rules_ids():
    before = _support_policy()
    after = _support_policy(PermissionRule.allow("role:auditor", ["read"], collection="tickets"))
    assert [permissions.rule_id(r) for r in before.rules] == [permissions.rule_id(r) for r in after.rules[:-1]]
    assert permissions.rule_id(after.rules[-1]) not in {permissions.rule_id(r) for r in before.rules}


def test_a_rule_id_is_its_source_and_content_not_its_reason():
    rule = PermissionRule.allow("registered", ["read"], collection="tickets", row_filter={"owner_id": "$user_id"})
    rid = permissions.rule_id(rule)
    assert rid.startswith("policy:") and len(rid) == len("policy:") + 12
    assert permissions.rule_id(dataclasses.replace(rule, reason="reworded")) == rid
    assert permissions.rule_id(dataclasses.replace(rule, not_applied=True)) == rid
    packaged = dataclasses.replace(rule, package="app-tickets")
    assert permissions.rule_id(packaged).startswith("app-tickets:")
    assert permissions.rule_id(packaged) != rid
    assert permissions.rule_id(dataclasses.replace(rule, actions=frozenset({"read", "update"}))) != rid
    # A package literally called "policy" cannot collide with operator rules.
    assert permissions.rule_id(dataclasses.replace(rule, package="policy")) != rid
    # Ids survive a round trip through the policy file.
    assert permissions.rule_id(permissions.rule_from_dict(permissions.rule_to_dict(packaged))) == \
        permissions.rule_id(packaged)


def test_every_shipped_rule_has_a_distinct_id():
    rules = shipped_rules()
    ids = [permissions.rule_id(r) for r in rules]
    assert len(set(ids)) == len(ids)


def test_the_trace_carries_no_record_data():
    """Ids are hashes of the rule alone and step details are fixed phrases,
    so a value stored in the row never reaches the trace."""
    marker = "zq-private-7731"
    record = {"id": marker, "owner_id": marker, "status": marker, "title": marker}
    for policy in _corner_policies()[:6] + [_support_policy()]:
        for subject in (SAM, PermissionSubject(user_id="ann"), None):
            for action in ("read", "update", "delete"):
                for collection in ("tickets", "notes", "ledger"):
                    evaluation = permissions.evaluate_permission(
                        subject, action, policy=policy, collection=collection, record=record, now=NOW)
                    text = json.dumps(permissions.trace_to_dict(evaluation.trace))
                    assert marker not in text


def test_a_not_applied_allow_is_listed_as_skipped_and_grants_nothing():
    widened = dataclasses.replace(
        PermissionRule.allow("registered", ["read"], collection="tickets", reason="widened"), not_applied=True)
    policy = PermissionPolicy(rules=(widened,))
    evaluation = _trace(PermissionSubject(user_id="bob"), "read", policy, collection="tickets", record=ANN_TICKET)
    assert not evaluation.decision.allowed
    allow_step = [s for s in evaluation.trace.steps if s.step == "allow"][0]
    assert allow_step.misses == (permissions.RuleMiss(permissions.rule_id(widened), 0, "not_applied"),)


def test_admin_access_mode_and_owner_fallback_are_named_steps():
    admin = _trace(PermissionSubject(user_id="x", roles=("admin",)), "delete", _support_policy(),
                   collection="tickets", record=ANN_TICKET).trace
    assert [(s.step, s.outcome) for s in admin.steps] == [("admin", "allowed")]
    assert admin.decided_by == "admin" and admin.rule_id is None

    public = _trace(None, "read", PermissionPolicy(access_mode="public"), collection="tickets").trace
    assert public.decided_by == "access_mode" and public.effect == "allow"

    owner = _trace(PermissionSubject(user_id="ann"), "update", _support_policy(),
                   collection="tickets", record=ANN_TICKET).trace
    assert owner.decided_by == "owner_fallback" and owner.reason == "record owner"

    opt_out = PermissionRule(effect="deny", principal="owner_fallback", actions=frozenset({"update"}),
                             collection="tickets", package="app-tickets")
    switched_off = _trace(PermissionSubject(user_id="ann"), "update", _support_policy(opt_out),
                          collection="tickets", record=ANN_TICKET).trace
    assert switched_off.effect == "deny" and switched_off.decided_by == "owner_fallback"
    assert switched_off.rule_id == permissions.rule_id(opt_out)

    refused = _trace(PermissionSubject(user_id="bob"), "update", _support_policy(),
                     collection="tickets", record=ANN_TICKET).trace
    assert refused.decided_by == "access_mode" and refused.effect == "deny"
    # Every step but "require", which a policy with no require rule does not record.
    assert [s.step for s in refused.steps] == [s for s in permissions.TRACE_STEPS if s != "require"]


def test_without_trace_no_trace_is_built():
    evaluation = permissions.evaluate_permission(SAM, "read", policy=_support_policy(), collection="tickets",
                                                 record=ANN_TICKET, now=NOW, trace=False)
    assert evaluation.trace is None
    assert evaluation.decision == permissions.check_permission(
        SAM, "read", policy=_support_policy(), collection="tickets", record=ANN_TICKET, now=NOW)


def test_check_permission_and_evaluate_permission_share_one_engine(monkeypatch):
    """One code path: both public functions return what _evaluate decided;
    only evaluate_permission(trace=True) hands it lists to record into."""
    calls = []
    real = permissions._evaluate

    def spy(*args):
        calls.append(args[-2] is not None)
        return real(*args)

    monkeypatch.setattr(permissions, "_evaluate", spy)
    policy = _support_policy()
    permissions.check_permission(SAM, "read", policy=policy, collection="tickets", now=NOW)
    permissions.evaluate_permission(SAM, "read", policy=policy, collection="tickets", now=NOW, trace=False)
    permissions.evaluate_permission(SAM, "read", policy=policy, collection="tickets", now=NOW)
    assert calls == [False, False, True]


def test_the_trace_dict_is_json():
    evaluation = _trace(SAM, "read", _support_policy(), collection="tickets", record=ANN_TICKET)
    payload = json.loads(json.dumps(permissions.trace_to_dict(evaluation.trace)))
    assert payload["rule_id"] == evaluation.trace.rule_id
    assert payload["steps"][-1]["misses"][0]["why"] == "row_filter"


def test_when_the_access_mode_refusal_stands_its_step_says_refused():
    """Review finding L2: with no step allowing, decided_by was access_mode
    while every step said "passed", so nothing in the steps said which one
    refused. u2 reading u1's note under role_based, with an owner_fallback
    marker on the collection."""
    marker = PermissionRule(effect="deny", principal="owner_fallback", actions=frozenset({"update"}),
                            collection="notes")
    policy = PermissionPolicy(access_mode="role_based", rules=(marker,))
    trace = _trace(PermissionSubject(user_id="u2"), "read", policy, collection="notes",
                   record={"id": "n1", "owner_id": "u1"}).trace
    assert trace.effect == "deny" and trace.decided_by == "access_mode"
    outcomes = {step.step: step.outcome for step in trace.steps}
    assert outcomes == {"admin": "passed", "deny": "passed", "access_mode": "refused",
                        "allow": "passed", "owner_fallback": "passed"}
    assert "this refusal stands" in [s for s in trace.steps if s.step == "access_mode"][0].detail


def test_an_owner_fallback_marker_is_not_reported_as_a_principal_miss():
    """Review finding L3: the marker is not about any subject; the deny step
    passes it for that reason, and it decides only at the owner fallback."""
    marker = PermissionRule(effect="deny", principal="owner_fallback", actions=frozenset({"update"}),
                            collection="notes")
    policy = PermissionPolicy(access_mode="role_based", rules=(marker,))
    trace = _trace(PermissionSubject(user_id="u1"), "update", policy, collection="notes",
                   record={"id": "n1", "owner_id": "u1"}).trace
    deny_step = [s for s in trace.steps if s.step == "deny"][0]
    assert deny_step.misses == (permissions.RuleMiss(permissions.rule_id(marker), 0, "owner_fallback_marker"),)
    assert trace.decided_by == "owner_fallback" and trace.rule_id == permissions.rule_id(marker)
    assert "owner_fallback_marker" in permissions.MISS_REASONS


def test_a_widened_rule_and_its_applied_form_share_an_id():
    """not_applied is the box's verdict at load, not part of the rule (see
    rule_id's docstring); the trace says it was skipped instead."""
    rule = PermissionRule.allow("registered", ["read"], collection="notes", reason="wide")
    assert permissions.rule_id(dataclasses.replace(rule, not_applied=True)) == permissions.rule_id(rule)
