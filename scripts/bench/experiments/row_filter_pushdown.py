#!/usr/bin/env python3
"""Row-filter pushdown: can a list request cost O(rows the user can see)?

EXPERIMENT ONLY. Imports the server, edits and monkeypatches nothing in it.

  row_filter_pushdown.py seeded  [--users 1000,3000]   equivalence + timings on multiuser.seed() data
  row_filter_pushdown.py fuzz    [--cases 200000]      adversarial slow-vs-pushdown equivalence
  row_filter_pushdown.py corpus  [--cases 200000]      same, over every rule shipped in packages/ (cases/10)
  row_filter_pushdown.py mutants                       break the planner on purpose; the fuzz must notice
  row_filter_pushdown.py lifecycle                     writes (classic + append storage) invalidate the index
  row_filter_pushdown.py all                           everything above

UPDATE (2026-11-28, later the same day): the engine changed under this
prototype and it was brought back in line. object_permissions.
_condition_matches now fails closed: scalar `eq` is `actual is not None and
actual == str(expected)`, so `eq` against a None value (an unresolved
$user_id / $account_id, a literal null) matches NOTHING -- it used to match
every row lacking the field. Consequences here: (a) no lookup ever needs
the "rows lacking the field" bucket, so the index no longer keeps one;
(b) the old `none_bucket` mutant described what is now the CORRECT
behaviour and was replaced by `empty_string` (an empty string is an
ordinary value and must not be folded into "missing"); (c) engine_drift()
compared constants only and did not notice the change, so it now also
PROBES _condition_matches with the None/empty table. Two more mutants
were added (`in_scalar`, `raw_key`): ten in all, each caught.

The real implementation this prototype argued for now exists:
object_permissions.plan_row_filter (the planner, sharing the engine's
functions and constants instead of mirroring them),
object_records.read_collection_records_for_plan (the index, an attribute
of the records cache entry), and DBBASIC_ROW_FILTER_INDEX=off|shadow|on in
object_server. The permanent tests are tests/test_row_filter_pushdown.py
and tests/test_row_filter_pushdown_http.py. This file is kept as what it
is: a second, independently written planner to check the first against.
It now reads the owner keys from object_permissions.OWNER_KEYS.

Re-run after the engine change and again after the engine was refactored
to share _equality_match_values with the real planner: 0 mismatches in
1,000,002 fuzz cases (2,000,004 comparisons; the slow path raised in
4,609 of them and the pushdown raised the same), 0 in 100,002 corpus
cases over the 246 shipped rules, 10/10 mutants caught, lifecycle and
seeded equivalent. The numbers below are from the original run.

RESULT (2026-11-28, .venv-jit, one laptop shared with other agents: indicative)
===========================================================================
Exactly equivalent in everything tried: 0 mismatches in 1,000,000 random
(subject, action, policy, collection, records) cases, each compared with
the planner told the check time and not told it (2,000,000 comparisons,
exceptions included); 0 in 30,000 cases over the 246 rules shipped in
packages/; 0 in ~4,000 comparisons on seeded data. The fuzz detects all 8
deliberate planner bugs in `mutants` within ~1,200 cases each.

  one user's visible notes        1,000 users / 10k rows   3,000 users / 30k rows
  permission filter, today              62 ms                    186 ms
  permission filter, pushdown         0.26 ms                   0.26 ms
  read rows + filter, today             63 ms                    190 ms
  read rows + filter, pushdown        0.45 ms                   0.45 ms
  index build, once per write            3 ms                  10-15 ms
  index memory (5 fields)             2.0 MiB                   6.4 MiB   (~215 bytes/row)

What is left of the request afterwards (about 7-12 ms, by subtraction, not
measured end to end) is identity resolution, redaction of every visible row
(~85 us/row, and it runs on all visible rows, not just the page), and JSON.

DESIGN NOTE (the argument, which is what outlives the numbers)
===========================================================================

The problem. GET /collections/{name}/records with enforcement on calls
object_server._filter_records_for_permission, which runs
object_permissions.check_permission once per row of the WHOLE collection
(each call walks every rule twice: a deny pass and an allow pass). The cost
is O(all rows x rules) for a user who can see forty of them.

The idea. Before the loop, derive a CANDIDATE set of row positions that is
a guaranteed superset of what the engine would allow, from per-field
equality buckets ({field: {str(value): [positions]}}), then run the REAL,
unmodified check_permission on the candidates only, in position order.
The engine stays the only authority: a planner bug can hide a row, it can
never show one. Hiding is what the equivalence fuzz below exists to catch.

Does the layer already exist? (AGENTS.md section 1.) Partly, and this
builds on it rather than beside it:
  - object_records._RECORDS_CACHE already holds, per collection file, the
    parsed records AND an `id_index` (id -> position). That is a one-field
    equality index with exactly the lifecycle wanted here. This proposal is
    "the id_index, for more fields, filled lazily" -- not a second cache.
  - object_records._OIDX_CACHE / .records.oidx is an id -> byte-offset
    sidecar for collections too big for _RECORDS_CACHE. Different regime
    (point reads over 500k rows); a field index does not belong there, and
    a collection that is not in _RECORDS_CACHE should simply not be
    planned (fallback: all rows).
  - object_records.filter_records / list_collection_records(where=...) and
    spec 58's query filters are a per-row scan through the same
    record_matches_filter. No planner, no field index exists anywhere
    (grepped: no owner/field index, no query planner, check_permission is
    called only from object_server.py).
  - scripts/bench/experiments/multiuser_fixes.py already prototyped
    "narrow the rules once per request". That is complementary: it makes
    each per-row check cheaper (still O(rows)); this makes there be fewer
    rows. They compose.

Where it would hook in. One function: _filter_records_for_permission
(two callers: the list handler and /search). Its body becomes "plan, then
loop over candidates instead of over everything". To also drop the O(rows)
dict copy that read_collection_records does before the filter, the list
handler would ask object_records for "the cached rows at these positions"
(copy + _surface_extra on candidates only) instead of copying all rows
first; that is the second half of the win and is measured separately
below. The planner itself belongs INSIDE object_permissions.py, next to
_matching_rule, so that the owner-key tuple and the operator vocabulary
are shared constants instead of mirrored ones (see Risks).

Index lifecycle. No invalidation logic of its own. A _RECORDS_CACHE entry
is replaced wholesale on every write (new tuple, new `records` list;
nothing cached is mutated in place -- its ALIASING SAFETY note), so the
index hangs off the entry: either a 6th tuple element (a dict filled
lazily per field) or, as prototyped here without touching the server, a
side dict validated by `index.records is cached_records_list`. A new list
means a new, empty index; the first plan after a write rebuilds the
fields it needs (measured below: a few ms per field per 10k rows). The
incremental cache paths (_refresh_records_cache_after_append) could later
maintain buckets incrementally for create/update; a delete shifts every
later position and must rebuild, exactly as id_index already does there.
Do the lazy rebuild first; the measurement says whether more is needed.

Fallback rules (planner returns "all rows", i.e. today's behaviour):
  1. no explicit policy; admin role; an access mode that allows the action
     without any rule (public / registered / subscription for read);
  2. a matching allow rule with no row filter and a non-owner principal;
  3. a matching allow rule whose filter has only ne / gte / lte / gt / lt
     conditions (an equality on ANY one field of the rule is enough to
     index it; the engine checks the rest);
  4. any unknown filter operator anywhere in the policy (the engine raises
     ValueError when a row reaches it; the same rows must reach it);
  5. object_id supplied (not the list path);
  6. a subject or policy whose shape the planner does not recognise, or
     ANY exception while planning;
  7. the index refuses a field (a `store: extra` field, whose surfaced
     value is not the cached column's value) and the rule has no other
     indexable condition;
  8. time windows, when the caller does not pin one `now` for both the
     plan and the checks: a not-yet-valid or expired allow rule is treated
     as possibly active (it only widens the candidates), and a deny rule
     with a window never short-circuits. Only a timestamp that can never
     parse (the engine treats that rule as permanently inactive) prunes.
Deny rules never narrow the candidates (ignoring them is always a
superset), with one exact exception: an unfiltered, window-less,
non-owner deny that matches the subject denies every row -> zero
candidates.
Always in the candidates: rows the subject owns (owner_id / user_id /
created_by), because _owner_fallback allows them with no rule at all.

What it does NOT speed up.
  - Collections the subject can see all of (rule 1/2 above): cost stays
    O(rows). A different, simpler optimisation applies there (the decision
    does not depend on the row; evaluate it once) -- not prototyped.
  - ne / range-only row filters.
  - The per-request O(rows) dict copy in read_collection_records, unless
    the hook is placed before that copy.
  - Identity resolution: _with_accessible_projects / _with_shared_records
    scan (and copy) the whole project_access, projects and record_shares
    collections on every request. The same field index serves those scans
    (measured below as a bonus), but it is a separate change.
  - Policy load (policy.json is re-parsed per request), JSON encoding,
    single-record reads, writes, websocket fan-out.
  - The first list after every write to the collection pays the rebuild.
  - Collections above DBBASIC_RECORDS_CACHE_MAX_ROWS (not cached, so not
    indexed).

Risks.
  - Drift. The planner mirrors four engine facts: the owner keys, which
    operators are equality-shaped, how eq/in/None/tuple values compare,
    and the order admin -> deny -> mode -> allow -> owner fallback. If the
    engine changes and the planner does not, rows vanish silently (no
    error, no leak). Mitigations: put the planner in object_permissions.py
    sharing the constants; keep the differential fuzz in tests/ forever;
    ship behind a flag with a shadow mode that computes both and logs any
    difference before it is allowed to serve.
  - The index must describe the exact list the positions are used on.
    Tie it to the cache entry by identity, never by collection name
    (`lifecycle` fails on every write when it is keyed by name). In the
    server this also means the rows and the index must come from ONE
    _cache_entry call: today the handler copies all rows first, and an
    index fetched a moment later could belong to a newer entry after a
    concurrent write. The engine would still refuse anything not allowed,
    but rows could go missing for that one request.
  - Time: pass ONE `now` to plan and checks per request (check_permission
    already accepts now=), or use the conservative mode.
  - Memory: one dict of position lists per indexed field per cached
    collection (measured below).

Tests a real implementation would need.
  - The differential fuzz (random policies/subjects/records, slow ==
    pushdown in content and order, exceptions included) as a permanent
    test, plus the mutation check: each deliberate planner bug in
    `mutants` must make it fail.
  - Every shipped package's rules.json through the same differential.
  - One named test per fallback rule above ("an admin is not planned",
    "an unknown operator is not planned", ...).
  - Lifecycle: create / update / delete / append-mode write / compaction
    each invalidate; a second process's write invalidates; a collection
    over the row threshold is not indexed.
  - A `store: extra` field in a row filter; duplicate ids in a hand-edited
    file with {"id": "$shared_records"}; a column absent from the file.
  - HTTP-level: list `total`, `has_more`, `revs`, redaction and 58 field
    filters unchanged with the flag on vs off.
"""
from __future__ import annotations

import argparse
import dataclasses
import os
import random
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts/bench"))

import object_permissions as op  # noqa: E402

# =====================================================================================
# The prototype: index + planner. Depends on object_permissions only.
# =====================================================================================

# The two facts mirrored from the engine. A real implementation would make these
# module constants in object_permissions.py that _subject_owns / _condition_matches
# read, so there is nothing to drift. Here engine_drift() is the tripwire instead.
OWNER_FIELDS = ("owner_id", "user_id", "created_by")
KNOWN_OPS = frozenset({"eq", "ne", "in", "gte", "lte", "gt", "lt"})

# Deliberate planner bugs, switched on only by the `mutants` command to prove the
# fuzz can see them. Empty in every other run.
SABOTAGE: set[str] = set()


def _engine_owner_keys() -> tuple | None:
    """The owner keys the engine reads: a module constant once the engine exports one
    (OWNER_KEYS), else the literal tuple inside _subject_owns."""
    exported = getattr(op, "OWNER_KEYS", None)
    if exported is not None:
        return tuple(exported)
    for const in op._subject_owns.__code__.co_consts:
        if isinstance(const, tuple) and const and all(isinstance(item, str) for item in const):
            return const
    return None


# (operator, field value as the engine sees it, resolved expected value) -> must match?
# The equality/membership half of tests/test_permission_missing_column.py's
# COMPARISON_TABLE: exactly the facts _condition_lists mirrors. Constants alone did
# not catch the fail-closed change to scalar `eq`; a behavioural probe does.
_ENGINE_PROBES = (
    ("eq", None, None, False), ("eq", "", None, False), ("eq", "7", None, False),
    ("eq", None, "7", False), ("eq", "7", "7", True), ("eq", "7", 7, True),
    ("eq", "", "", True), ("eq", None, "", False),
    ("eq", None, (), False), ("eq", None, (None,), False), ("eq", "p1", ("p1", None), True),
    ("eq", "", ("",), True), ("eq", "['a']", ["a"], True),
    ("in", None, None, False), ("in", None, (None,), False), ("in", "7", "7", True),
    ("in", "7", [None, 7], True), ("in", "", ("", "7"), True), ("in", "", (), False),
    ("in", "7", {"7"}, True), ("in", "7", frozenset({"8"}), False),
)


def engine_drift() -> str | None:
    """Return why the planner must not be trusted against this engine, or None."""
    if op.FILTER_OPERATORS != KNOWN_OPS:
        return "FILTER_OPERATORS changed"
    if _engine_owner_keys() != OWNER_FIELDS:
        return "_subject_owns no longer reads exactly owner_id/user_id/created_by"
    for operator, actual, resolved, expected in _ENGINE_PROBES:
        if op._condition_matches(operator, actual, resolved) is not expected:
            return f"_condition_matches({operator!r}, {actual!r}, {resolved!r}) is no longer {expected}"
    return None


class NotIndexable(Exception):
    """The index refuses this field; the planner must not narrow on it."""


class FieldIndex:
    """Lazy per-field equality buckets over ONE specific records list.

    buckets(field)[key] is the ascending list of positions whose
    `record.get(field)` stringifies (the engine's _string_value: str()) to
    `key`. A row whose field is missing or None is in NO bucket: since the
    engine's fail-closed fix no equality or membership condition can match
    it, so nothing ever needs to look it up.
    """

    __slots__ = ("records", "unindexable", "_fields", "build_seconds")

    def __init__(self, records: Sequence[Mapping[str, Any]], unindexable: frozenset[str] = frozenset()):
        self.records = records
        self.unindexable = unindexable
        self._fields: dict[str, dict[str | None, list[int]]] = {}
        self.build_seconds: dict[str, float] = {}

    def buckets(self, field: str) -> dict[str | None, list[int]]:
        found = self._fields.get(field)
        if found is not None:
            return found
        if field in self.unindexable:
            raise NotIndexable(field)
        started = time.perf_counter()
        built: dict[str | None, list[int]] = {}
        for position, record in enumerate(self.records):
            value = record.get(field)
            if value is None:
                continue                                 # matches no eq / in, ever
            key = value if "raw_key" in SABOTAGE else str(value)
            bucket = built.get(key)
            if bucket is None:
                built[key] = [position]
            else:
                bucket.append(position)
        self.build_seconds[field] = time.perf_counter() - started
        self._fields[field] = built          # one assignment: a concurrent reader sees none or all of it
        return built

    def positions(self, field: str, key: str | None) -> Sequence[int]:
        return self.buckets(field).get(key, ())


@dataclasses.dataclass(frozen=True)
class Plan:
    positions: tuple[int, ...] | None        # None = every row (fallback); else ascending positions
    reason: str

    @property
    def is_fallback(self) -> bool:
        return self.positions is None


def _all(reason: str) -> Plan:
    return Plan(None, reason)


_SEQ = (tuple, list)


def _shape_problem(subject: Any, action: Any, policy: Any, collection: Any, now: Any) -> str | None:
    """Refuse anything policy_from_dict / subject_from_dict / a session could not have produced.

    With these shapes the engine has exactly one way to raise while filtering
    rows (an unknown operator, handled separately), so a narrowed row set
    cannot swallow an exception the full scan would have raised.
    """
    if not isinstance(action, str):
        return "action is not a string"
    if collection is not None and not isinstance(collection, str):
        return "collection is not a string"
    if now is not None and not isinstance(now, datetime):
        return "now is not a datetime"
    if not isinstance(subject, op.PermissionSubject):
        return "subject is not a PermissionSubject"
    if subject.user_id is not None and not isinstance(subject.user_id, str):
        return "subject.user_id is not a string"
    if subject.account_id is not None and not isinstance(subject.account_id, str):
        return "subject.account_id is not a string"
    for name in ("roles", "subscriptions", "project_ids", "owned_project_ids", "writable_project_ids"):
        value = getattr(subject, name)
        if not isinstance(value, _SEQ) or not all(isinstance(item, str) for item in value):
            return f"subject.{name} is not a sequence of strings"
    for name in ("shared_records", "writable_shared_records"):
        value = getattr(subject, name)
        if not isinstance(value, Mapping) or not all(isinstance(v, _SEQ) for v in value.values()):
            return f"subject.{name} is not a mapping of sequences"
    if not isinstance(policy, op.PermissionPolicy):
        return "policy is not a PermissionPolicy"
    if not isinstance(policy.access_mode, str):
        return "access_mode is not a string"
    if not isinstance(policy.admin_roles, _SEQ) or not all(isinstance(r, str) for r in policy.admin_roles):
        return "admin_roles is not a sequence of strings"
    if not isinstance(policy.user_roles, Mapping) or not all(
        isinstance(v, _SEQ) and all(isinstance(r, str) for r in v) for v in policy.user_roles.values()
    ):
        return "user_roles is not a mapping of string sequences"
    if not isinstance(policy.rules, _SEQ):
        return "rules is not a sequence"
    for rule in policy.rules:
        if not isinstance(rule, op.PermissionRule):
            return "a rule is not a PermissionRule"
        if not isinstance(rule.effect, str) or not isinstance(rule.principal, str):
            return "rule effect/principal is not a string"
        if not isinstance(rule.actions, (frozenset, set, tuple, list)):
            return "rule.actions is not a collection"
        if rule.collection is not None and not isinstance(rule.collection, str):
            return "rule.collection is not a string"
        if rule.object_id is not None and not isinstance(rule.object_id, str):
            return "rule.object_id is not a string"
        if not isinstance(rule.row_filter, Mapping) or not all(isinstance(k, str) for k in rule.row_filter):
            return "rule.row_filter is not a mapping with string keys"
        for stamp in (rule.valid_from, rule.expires_at):
            if stamp is not None and not isinstance(stamp, str):
                return "rule time window is not a string"
    return None


def _possibly_active(rule: op.PermissionRule, now: datetime | None) -> bool:
    """May this rule be active when the engine evaluates it?"""
    if now is not None:
        return op._rule_is_active(rule, now)             # caller pins the same `now` for the checks
    if "time_prune" in SABOTAGE:
        return op._rule_is_active(rule, datetime(2000, 1, 1, tzinfo=timezone.utc))
    for stamp in (rule.valid_from, rule.expires_at):
        if stamp is not None and op._parse_timestamp(stamp) is None:
            return False                                 # unparseable: inactive at every instant
    return True


def _certainly_active(rule: op.PermissionRule, now: datetime | None) -> bool:
    if now is not None:
        return op._rule_is_active(rule, now)
    if "deny_ignores_window" in SABOTAGE:
        return True
    return rule.valid_from is None and rule.expires_at is None


def _static_match(rule: op.PermissionRule, action: str, collection: str | None) -> bool:
    """The parts of _matching_rule that depend on neither the row nor the subject."""
    return op._action_matches(rule, action) and op._resource_matches(rule, collection=collection, object_id=None)


def _owner_lists(index: FieldIndex, user_id: str) -> list[Sequence[int]]:
    fields = OWNER_FIELDS[:1] if "owner_one_key" in SABOTAGE else OWNER_FIELDS
    return [index.positions(field, user_id) for field in fields]


def _condition_lists(
    index: FieldIndex, field: str, operator: str, resolved: Any
) -> list[Sequence[int]] | None:
    """Positions that can satisfy one condition, or None when it cannot be indexed.

    Mirrors object_permissions._condition_matches for `eq` and `in` only.
    """
    if operator == "ne" and "ne_as_eq" in SABOTAGE:
        operator = "eq"
    if operator == "eq":
        if isinstance(resolved, tuple):                  # a $-variable that resolved to a membership set
            members = {op._string_value(item) for item in resolved}
            return [index.positions(field, member) for member in members if member is not None]
        key = op._string_value(resolved)
        if key is None:
            return []                                    # eq against nothing matches nothing (fail closed)
        if key == "" and "empty_string" in SABOTAGE:
            return []
        return [index.positions(field, key)]
    if operator == "in":
        if "in_scalar" in SABOTAGE and not isinstance(resolved, (tuple, list, set, frozenset)):
            return []
        members = resolved if isinstance(resolved, (tuple, list, set, frozenset)) else (resolved,)
        allowed = {op._string_value(item) for item in members}
        return [index.positions(field, member) for member in allowed if member is not None]
    return None                                          # ne / ordered: a complement or a range


def _size(lists: list[Sequence[int]]) -> int:
    return sum(len(item) for item in lists)


def plan_candidates(
    subject: op.PermissionSubject | None,
    action: str,
    *,
    policy: op.PermissionPolicy | None,
    collection: str | None,
    index: FieldIndex,
    now: datetime | None = None,
) -> Plan:
    """Positions that are a superset of the rows check_permission(record=row) allows.

    `now`: pass the SAME datetime the checks will be given and time windows are
    evaluated exactly; pass None and they are treated conservatively.
    Never raises: any surprise is a fallback to all rows.
    """
    try:
        return _plan(subject, action, policy=policy, collection=collection, index=index, now=now)
    except NotIndexable as exc:
        return _all(f"owner field not indexable: {exc}")
    except Exception as exc:  # noqa: BLE001 - the whole point: never be the reason a request differs
        return _all(f"planner error: {type(exc).__name__}: {exc}")


_DRIFT = engine_drift()


def _plan(subject, action, *, policy, collection, index, now) -> Plan:
    if _DRIFT:
        return _all(f"engine drift: {_DRIFT}")
    if policy is None:
        return _all("no explicit policy")
    actor = subject or op.PermissionSubject.anonymous()
    problem = _shape_problem(actor, action, policy, collection, now)
    if problem:
        return _all(f"unrecognised shape: {problem}")
    act = action.lower()

    for rule in policy.rules:
        for expected in rule.row_filter.values():
            for condition in op._iter_conditions(expected):
                if op._condition_op_value(condition)[0] not in KNOWN_OPS:
                    return _all("policy contains an unknown filter operator")

    if op.subject_has_admin_role(actor, policy):
        return _all("admin role")

    # An unfiltered deny that matches the subject denies every row (deny runs before
    # the access mode and before any allow rule).
    for rule in policy.rules:
        if rule.effect != "deny" or rule.row_filter or rule.principal == "owner":
            continue
        if (
            _certainly_active(rule, now)
            and _static_match(rule, act, collection)
            and op.principal_matches(rule.principal, actor, policy, record=None)
        ):
            return Plan((), "an unfiltered deny rule matches the subject")

    # Ask the engine itself whether the access mode allows this without any rule.
    if "no_mode_probe" not in SABOTAGE:
        probe = op.check_permission(
            actor, act, policy=dataclasses.replace(policy, rules=()), collection=collection, record=None, now=now
        )
        if probe.allowed:
            return _all(f"allowed without rules: {probe.reason}")

    chosen: list[Sequence[int]] = []

    # _owner_fallback: an owned row is allowed with no rule at all.
    if actor.user_id is not None and act in op.OWNER_ACTIONS and "no_owner_fallback" not in SABOTAGE:
        chosen.extend(_owner_lists(index, actor.user_id))

    for number, rule in enumerate(policy.rules):
        if rule.effect != "allow" or not _possibly_active(rule, now) or not _static_match(rule, act, collection):
            continue
        options: list[list[Sequence[int]]] = []
        if rule.principal == "owner":
            if actor.user_id is None:
                continue                                   # _subject_owns is False for everyone anonymous
            options.append(_owner_lists(index, actor.user_id))
        elif not op.principal_matches(rule.principal, actor, policy, record=None):
            continue
        for field, expected in rule.row_filter.items():
            for condition in op._iter_conditions(expected):
                operator, raw = op._condition_op_value(condition)
                resolved = op._resolve_filter_value(raw, actor, collection=collection)
                try:
                    lists = _condition_lists(index, field, operator, resolved)
                except NotIndexable:
                    lists = None
                if lists is not None:
                    options.append(lists)
        if not options:
            return _all(f"allow rule #{number} ({rule.principal}) has no indexable constraint")
        chosen.extend(min(options, key=_size))             # any ONE ANDed condition is a superset
        if "first_rule_only" in SABOTAGE:
            break

    positions: set[int] = set()
    for item in chosen:
        positions.update(item)
    return Plan(tuple(sorted(positions)), "indexed")


def visible_slow(records, subject, action, *, policy, collection, now=None) -> list[int]:
    """Today's behaviour: the real engine on every row. Returns allowed positions."""
    check = op.check_permission
    return [
        position
        for position, record in enumerate(records)
        if check(subject, action, policy=policy, collection=collection, record=record, now=now).allowed
    ]


def visible_pushdown(records, subject, action, *, policy, collection, index, now=None, plan_now=None):
    """The real engine on the planner's candidates only. Returns (allowed positions, plan)."""
    plan = plan_candidates(subject, action, policy=policy, collection=collection, index=index, now=plan_now)
    check = op.check_permission
    positions = range(len(records)) if plan.positions is None else plan.positions
    allowed = [
        position
        for position in positions
        if check(subject, action, policy=policy, collection=collection, record=records[position], now=now).allowed
    ]
    return allowed, plan


# =====================================================================================
# Lifecycle adapter: hang the index off object_records' own cache entry.
# =====================================================================================

_INDEX_BY_PATH: dict[str, FieldIndex] = {}


def index_for_collection(collection: str, base_dir: Path) -> FieldIndex:
    """The index for the collection's CURRENT _RECORDS_CACHE entry.

    Valid exactly as long as the cache keeps handing out the same records list:
    every write installs a new list (nothing cached is mutated in place), so
    list identity is the invalidation key and no second stat/signature exists.
    In the server this would be a slot on the cache entry, not a side dict.
    """
    import object_records

    path = object_records.collection_records_file(collection, base_dir=base_dir)
    _fields, cached, _id_index = object_records._cache_entry(collection, path)
    extra = frozenset(object_records._extra_field_names(collection, base_dir=base_dir, roots=None))
    key = str(path.resolve(strict=False))
    index = _INDEX_BY_PATH.get(key)
    if index is None or index.records is not cached or index.unindexable != extra:
        index = _INDEX_BY_PATH[key] = FieldIndex(cached, unindexable=extra)
    return index


# =====================================================================================
# Harness 1: seeded data (scripts/bench/multiuser.py seed), equivalence + timings
# =====================================================================================

def _median_ms(fn, repeat: int = 7) -> float:
    fn()
    samples = []
    for _ in range(repeat):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    return statistics.median(samples)


def _server_env(tmp: Path) -> None:
    """The environment scripts/bench/multiuser.py gives its server; set before object_server is imported."""
    os.environ.update(
        DBBASIC_OBJECTS_DIR=str(tmp / "objects"), DBBASIC_ADMIN_TOKEN="admin-t",
        DBBASIC_ENABLE_PERMISSION_ENFORCEMENT="true", DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT="true",
        DBBASIC_MAX_CONCURRENT_REQUESTS="0", DBBASIC_MAX_CONCURRENT_EXECUTIONS="0",
    )
    os.environ.pop("DBBASIC_RATE_LIMIT_REQUESTS", None)


def _add_variety(data: Path, users: int) -> int:
    """Append rows seed() does not produce: public notes, ownerless notes, notes filed in
    someone else's project. Same TSV shape seed() writes."""
    path = data / "collections" / "notes" / "records.tsv"
    if path.read_text().split("\n", 1)[0].split("\t") != ["id", "content", "project_id", "is_public", "owner_id"]:
        return 0
    rng = random.Random(7)
    added = 0
    with open(path, "a") as handle:
        for i in range(max(users // 20, 3)):
            owner = rng.randrange(users)
            handle.write(f"pub{i}\tpublic note {i}\t\ttrue\tu{owner}\n")
            handle.write(f"orphan{i}\townerless note {i}\tp{rng.randrange(users)}_0\tfalse\t\n")
            handle.write(f"guest{i}\tnote in another user's project\tp{rng.randrange(users)}_0\tfalse\tu{owner}\n")
            added += 3
    return added


def run_seeded(users: int, sample: int) -> dict:
    import multiuser

    tmp = Path(tempfile.mkdtemp(prefix="pushdown-"))
    try:
        (tmp / "objects").mkdir()
        tokens = multiuser.seed(tmp, users)
        data = tmp / "data"
        _server_env(tmp)
        import object_permission_store
        import object_records
        import object_server

        policy = object_permission_store.load_policy(data)
        rng = random.Random(users)
        picked = sorted({0, 1, users - 1, *rng.sample(range(users), min(sample, users))})
        subjects = [(f"u{i}", object_server._subject_for_user(f"u{i}")) for i in picked]
        subjects += [
            ("anonymous", op.PermissionSubject.anonymous()),
            ("admin", op.PermissionSubject(user_id="admin", roles=("admin",))),
            ("stranger", op.PermissionSubject(user_id="nobody-at-all")),
            ("empty-id", op.PermissionSubject(user_id="")),
        ]

        # ---- timings: one signed-in user listing notes ----
        records = object_records.read_collection_records("notes", base_dir=data)
        subject = subjects[0][1]                                    # u0
        index = FieldIndex(records)
        plan = plan_candidates(subject, "read", policy=policy, collection="notes", index=index)
        visible = visible_slow(records, subject, "read", policy=policy, collection="notes")

        def slow_filter():
            return object_server._filter_records_for_permission(
                records, collection="notes", subject=subject, policy=policy, redact=False)

        def pushdown_filter():
            p = plan_candidates(subject, "read", policy=policy, collection="notes", index=index)
            return object_server._filter_records_for_permission(
                [records[i] for i in p.positions], collection="notes", subject=subject, policy=policy, redact=False)

        def plan_only():
            return plan_candidates(subject, "read", policy=policy, collection="notes", index=index)

        def slow_read_and_filter():
            rows = object_records.read_collection_records("notes", base_dir=data)
            return object_server._filter_records_for_permission(
                rows, collection="notes", subject=subject, policy=policy, redact=False)

        extra = object_records._extra_field_names("notes", base_dir=data, roots=None)

        def pushdown_read_and_filter():
            cached_index = index_for_collection("notes", data)
            p = plan_candidates(subject, "read", policy=policy, collection="notes", index=cached_index)
            rows = [object_records._surface_extra(dict(cached_index.records[i]), extra_names=extra) for i in p.positions]
            return object_server._filter_records_for_permission(
                rows, collection="notes", subject=subject, policy=policy, redact=False)

        assert slow_filter() == pushdown_filter() == slow_read_and_filter() == pushdown_read_and_filter()

        result = {
            "users": users, "rows": len(records), "rules": len(policy.rules), "mode": policy.access_mode,
            "visible": len(visible), "candidates": len(plan.positions) if plan.positions is not None else None,
            "slow_filter_ms": _median_ms(slow_filter),
            "pushdown_filter_ms": _median_ms(pushdown_filter, 25),
            "plan_ms": _median_ms(plan_only, 25),
            "slow_read_filter_ms": _median_ms(slow_read_and_filter),
            "pushdown_read_filter_ms": _median_ms(pushdown_read_and_filter, 25),
            "read_copy_ms": _median_ms(lambda: object_records.read_collection_records("notes", base_dir=data)),
        }

        # ---- other subjects, for spread (median over 12 users) ----
        spread_slow, spread_fast = [], []
        for _label, who in subjects[1:13]:
            started = time.perf_counter()
            a = object_server._filter_records_for_permission(records, collection="notes", subject=who, policy=policy, redact=False)
            spread_slow.append((time.perf_counter() - started) * 1000)
            started = time.perf_counter()
            p = plan_candidates(who, "read", policy=policy, collection="notes", index=index)
            b = object_server._filter_records_for_permission(
                [records[i] for i in p.positions], collection="notes", subject=who, policy=policy, redact=False)
            spread_fast.append((time.perf_counter() - started) * 1000)
            assert a == b
        result["spread_slow_ms"] = statistics.median(spread_slow)
        result["spread_fast_ms"] = statistics.median(spread_fast)

        # ---- index build time and memory (the fields the notes rules + the owner fallback ask for) ----
        cached = object_records._cached_records_ref("notes", base_dir=data)
        tracemalloc.start()
        before = tracemalloc.take_snapshot()
        fresh = FieldIndex(cached)
        plan_candidates(subject, "read", policy=policy, collection="notes", index=fresh)
        after = tracemalloc.take_snapshot()
        tracemalloc.stop()
        result["index_bytes"] = sum(stat.size_diff for stat in after.compare_to(before, "filename") if stat.size_diff > 0)
        timing = FieldIndex(cached)                                 # build again without tracemalloc's overhead
        plan_candidates(subject, "read", policy=policy, collection="notes", index=timing)
        result["index_fields"] = {name: seconds * 1000 for name, seconds in timing.build_seconds.items()}
        result["index_build_ms"] = sum(timing.build_seconds.values()) * 1000

        # ---- context: what else a list request pays (not touched by pushdown) ----
        headers = {"authorization": f"Bearer {tokens[0]}"}
        result["identity_ms"] = _median_ms(lambda: object_server._permission_identity(headers))
        result["policy_load_ms"] = _median_ms(lambda: object_permission_store.load_policy(data))
        seen = slow_filter()
        result["redact_ms"] = _median_ms(lambda: object_server._redact_records_for_permission(
            seen, collection="notes", subject=subject, policy=policy))
        result["request_ms"] = _median_ms(lambda: _asgi_list(object_server, tokens[0]), 9)

        # ---- bonus: the same index answers identity's two grant scans exactly ----
        base_subject = op.PermissionSubject(user_id="u0")
        real_subject = object_server._with_accessible_projects(base_subject)

        def indexed_projects():
            access = index_for_collection("project_access", data)
            projects = index_for_collection("projects", data)
            rows = [access.records[i] for i in access.positions("user_id", "u0") if access.records[i].get("project_id")]
            owned = [projects.records[i]["id"] for i in projects.positions("owner_id", "u0") if projects.records[i].get("id")]
            ids = [r["project_id"] for r in rows]
            writable = [r["project_id"] for r in rows if r.get("permission") == "write"]
            if not ids and not owned:
                return base_subject
            return base_subject.with_projects(dict.fromkeys(ids), dict.fromkeys(owned), dict.fromkeys(writable))

        result["grants_equal"] = indexed_projects() == real_subject
        result["grants_slow_ms"] = _median_ms(lambda: object_server._with_accessible_projects(base_subject))
        result["grants_indexed_ms"] = _median_ms(indexed_projects, 25)

        # ---- equivalence, through the server's own filter function where one exists ----
        added = _add_variety(data, users)
        compared = mismatches = fallbacks = 0
        tight_candidates = tight_visible = 0
        for collection in ("notes", "projects", "project_access", "views", "site_routes"):
            records = object_records.read_collection_records(collection, base_dir=data)
            index = FieldIndex(records)
            for label, subject in subjects:
                for action in ("read", "update", "delete"):
                    slow = visible_slow(records, subject, action, policy=policy, collection=collection)
                    fast, plan = visible_pushdown(records, subject, action, policy=policy, collection=collection, index=index)
                    compared += 1
                    fallbacks += plan.is_fallback
                    if not plan.is_fallback:
                        tight_candidates += len(plan.positions)
                        tight_visible += len(fast)
                    if slow != fast:
                        mismatches += 1
                        print(f"  MISMATCH {collection} {label} {action}: slow {len(slow)} rows, pushdown {len(fast)} ({plan.reason})")
                if collection == "notes":
                    # the server's real function, on everything vs on the candidates: content AND order
                    real = object_server._filter_records_for_permission(
                        records, collection=collection, subject=subject, policy=policy, redact=False)
                    plan = plan_candidates(subject, "read", policy=policy, collection=collection, index=index)
                    subset = records if plan.positions is None else [records[p] for p in plan.positions]
                    pushed = object_server._filter_records_for_permission(
                        subset, collection=collection, subject=subject, policy=policy, redact=False)
                    compared += 1
                    if real != pushed:
                        mismatches += 1
                        print(f"  MISMATCH (server filter fn) notes {label}: {len(real)} vs {len(pushed)}")

        result.update(extra_rows=added, compared=compared, mismatches=mismatches, fallbacks=fallbacks,
                      tightness=(tight_candidates, tight_visible), subjects=len(subjects))
        return result
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _asgi_list(object_server, token: str) -> int:
    """One GET /collections/notes/records?limit=20 through the real, unpatched ASGI app."""
    import asyncio

    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/collections/notes/records", "query_string": b"limit=20",
             "headers": [(b"authorization", f"Bearer {token}".encode()), (b"accept", b"application/json"), (b"host", b"x")],
             "client": ("127.0.0.1", 1)}
    asyncio.run(object_server.app(scope, receive, send))
    assert sent[0]["status"] == 200, sent[0]
    return sent[0]["status"]


def cmd_lifecycle() -> bool:
    """Does an index that hangs off the _RECORDS_CACHE entry stay exact across writes?

    Classic storage, then append storage (the schema flipped in the temp dir), then a
    `store: extra` field: after every write the index must be a NEW object and the
    pushdown result must equal the server's own read + filter.
    """
    import multiuser

    tmp = Path(tempfile.mkdtemp(prefix="pushdown-life-"))
    try:
        (tmp / "objects").mkdir()
        multiuser.seed(tmp, 60)
        _server_env(tmp)
        data = tmp / "data"
        import object_permission_store
        import object_records
        import object_schemas
        import object_server

        policy = object_permission_store.load_policy(data)
        subjects = [object_server._subject_for_user(f"u{i}") for i in (0, 1, 2, 59)] + [
            op.PermissionSubject.anonymous(), op.PermissionSubject(user_id="nobody-at-all")]
        seen_indexes: list[FieldIndex] = []
        ok = True

        def exact(label: str, active_policy=None, expect_new: bool = True) -> None:
            nonlocal ok
            active = active_policy or policy
            index = index_for_collection("notes", data)
            fresh = all(index is not earlier for earlier in seen_indexes)
            seen_indexes.append(index)
            extra = object_records._extra_field_names("notes", base_dir=data, roots=None)
            same = True
            for subject in subjects:
                rows = object_records.read_collection_records("notes", base_dir=data)
                slow = object_server._filter_records_for_permission(
                    rows, collection="notes", subject=subject, policy=active, redact=False)
                plan = plan_candidates(subject, "read", policy=active, collection="notes", index=index)
                positions = range(len(index.records)) if plan.positions is None else plan.positions
                picked = [object_records._surface_extra(dict(index.records[i]), extra_names=extra) for i in positions]
                fast = object_server._filter_records_for_permission(
                    picked, collection="notes", subject=subject, policy=active, redact=False)
                same = same and slow == fast
            good = same and (fresh or not expect_new)
            ok = ok and good
            print(f"  {'ok  ' if good else 'FAIL'} {label}: results equal {same}, index is a new object {fresh}")

        def write_round(mode: str) -> None:
            created = object_records.create_collection_record(
                "notes", {"content": f"created in {mode} mode", "owner_id": "u0", "is_public": "false"},
                base_dir=data, actor="u0")
            exact(f"{mode}: after create")
            object_records.create_collection_record(
                "notes", {"content": f"second create in {mode} mode", "owner_id": "u1", "is_public": "true"},
                base_dir=data, actor="u1")
            exact(f"{mode}: after a second create")
            object_records.update_collection_record("notes", "n5_0", {"is_public": "true"}, base_dir=data, actor="u5")
            exact(f"{mode}: after update (a stranger's note made public)")
            object_records.update_collection_record("notes", created["id"], {"owner_id": "u2"}, base_dir=data, actor="u0")
            exact(f"{mode}: after update (owner changed)")
            object_records.delete_collection_record("notes", f"n1_{3 if mode == 'classic' else 4}", base_dir=data, actor="u1")
            exact(f"{mode}: after delete")

        def out_of_band(note_id: str, owner: str) -> None:
            """Append one row straight to the file, as another process (or seed()) would."""
            path = data / "collections" / "notes" / "records.tsv"
            header = path.read_text().split("\n", 1)[0].split("\t")
            row = {"id": note_id, "content": "written behind the cache's back", "is_public": "true", "owner_id": owner}
            with open(path, "a") as handle:
                handle.write("\t".join(row.get(column, "") for column in header) + "\n")

        exact("before any write")
        exact("no write in between (the same index object is expected back)", expect_new=False)
        ok = ok and seen_indexes[-1] is seen_indexes[-2]
        seen_indexes.pop()
        out_of_band("oob-classic", "u3")
        exact("classic: after another process appended to the file")
        write_round("classic")

        schema = object_schemas.get_schema("notes", base_dir=data)
        object_schemas.replace_schema("notes", {**schema, "storage": "append"}, base_dir=data)
        write_round("append")
        folds = object_records._INCREMENTAL_CACHE_FOLDS
        out_of_band("oob-append", "u4")
        exact("append: after another process appended (the cache's incremental tail fold)")
        took_fold = object_records._INCREMENTAL_CACHE_FOLDS == folds + 1
        ok = ok and took_fold
        print(f"  {'ok  ' if took_fold else 'FAIL'} ...and that read really took the incremental-fold path: {took_fold}")

        # a `store: extra` field lives inside the JSON `extra` column; the row the engine sees has
        # it surfaced at the top level, the cached row does not.
        schema = object_schemas.get_schema("notes", base_dir=data)
        fields = list(schema["fields"]) + [{"name": "team", "type": "text", "store": "extra"}]
        object_schemas.replace_schema("notes", {**schema, "fields": fields}, base_dir=data)
        for owner, team in (("u7", "red"), ("u8", "blue"), ("u9", "red")):
            object_records.create_collection_record(
                "notes", {"content": f"{team} team note", "owner_id": owner, "team": team}, base_dir=data, actor=owner)
        team_policy = dataclasses.replace(policy, rules=policy.rules + (
            op.PermissionRule.allow("registered", ["read"], collection="notes", row_filter={"team": "red"}),))
        exact("extra-stored field in a row filter (index refuses the field, planner falls back)", team_policy)
        index = index_for_collection("notes", data)
        naive = FieldIndex(index.records)                           # an index that does NOT know about `extra`
        subject = subjects[0]
        rows = object_records.read_collection_records("notes", base_dir=data)
        truth = visible_slow(rows, subject, "read", policy=team_policy, collection="notes")
        wrong = plan_candidates(subject, "read", policy=team_policy, collection="notes", index=naive)
        hidden = sorted(set(truth) - set(wrong.positions or ()))
        print(f"  {'ok  ' if hidden else 'FAIL'} the same filter through an index that ignores `extra` would hide "
              f"{len(hidden)} of {len(truth)} visible rows (why fallback rule 7 exists)")
        return ok and bool(hidden)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def cmd_seeded(sizes: list[int], sample: int) -> bool:
    ok = True
    for users in sizes:
        r = run_seeded(users, sample)
        ok = ok and r["mismatches"] == 0 and r["grants_equal"]
        cand, vis = r["tightness"]
        print(f"\n=== {r['users']} users: notes has {r['rows']} rows, policy has {r['rules']} rules, access_mode {r['mode']}")
        print(f"  u0 sees {r['visible']} of {r['rows']} notes; planner offered {r['candidates']} candidates")
        print(f"  permission filter only   slow {r['slow_filter_ms']:8.2f} ms   pushdown {r['pushdown_filter_ms']:7.3f} ms "
              f"(of which plan {r['plan_ms']:.3f})   {r['slow_filter_ms'] / r['pushdown_filter_ms']:6.0f}x")
        print(f"  read rows + filter       slow {r['slow_read_filter_ms']:8.2f} ms   pushdown {r['pushdown_read_filter_ms']:7.3f} ms "
              f"                      {r['slow_read_filter_ms'] / r['pushdown_read_filter_ms']:6.0f}x   "
              f"(copying all rows alone: {r['read_copy_ms']:.2f} ms)")
        print(f"  12 other users, median   slow {r['spread_slow_ms']:8.2f} ms   pushdown {r['spread_fast_ms']:7.3f} ms")
        fields = ", ".join(f"{k} {v:.2f}" for k, v in r["index_fields"].items())
        print(f"  index: build {r['index_build_ms']:.2f} ms once per write to the collection ({fields}); "
              f"{r['index_bytes'] / 1024:.0f} KiB = {r['index_bytes'] / r['rows']:.0f} bytes/row")
        print(f"  not touched by pushdown: identity {r['identity_ms']:.2f} ms, policy load {r['policy_load_ms']:.2f} ms, "
              f"redacting the {r['visible']} visible rows {r['redact_ms']:.2f} ms")
        saved = r["slow_read_filter_ms"] - r["pushdown_read_filter_ms"]
        print(f"  whole GET /collections/notes/records?limit=20, real ASGI app in-process, UNPATCHED: {r['request_ms']:.1f} ms; "
              f"minus the {saved:.1f} ms above = about {r['request_ms'] - saved:.1f} ms (arithmetic, not a measurement)")
        print(f"  bonus, project grants for one subject: scan {r['grants_slow_ms']:.2f} ms -> indexed {r['grants_indexed_ms']:.3f} ms, "
              f"same subject: {r['grants_equal']}")
        print(f"  equivalence (after appending {r['extra_rows']} public / ownerless / cross-project notes): {r['compared']} "
              f"(subject, action, collection) comparisons over {r['subjects']} subjects, {r['mismatches']} MISMATCHES, "
              f"{r['fallbacks']} planned as 'all rows'; indexed plans checked {cand} candidate rows for {vis} visible")
    return ok


# =====================================================================================
# Harness 2: adversarial equivalence fuzz
# =====================================================================================

T0 = datetime(2026, 6, 1, tzinfo=timezone.utc)                     # the instant every fuzz check runs at
POOL = ["u1", "u2", "u3", "", "a", "b", "p1", "p2", "p3", "true", "false", "1", "2", "10", "None", "r1", "r2"]
FIELDS = ["id", "owner_id", "user_id", "created_by", "project_id", "is_public", "status", "account_id", "n", "when"]
VARIABLES = ["$user_id", "$account_id", "$accessible_projects", "$owned_projects", "$writable_projects",
             "$shared_records", "$writable_shared_records", "$not_a_variable"]
STAMPS = ["2020-01-01T00:00:00Z", "2030-01-01T00:00:00Z", "2026-06-01T00:00:00Z", "2026-06-01T00:00:00+00:00",
          "2026-01-01T00:00:00", "2026-06-02", "not a time", ""]
COLLECTIONS = ["notes", "tasks"]


@dataclasses.dataclass
class Case:
    policy: op.PermissionPolicy
    subject: op.PermissionSubject | None
    action: str
    collection: str | None
    records: list[dict[str, Any]]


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


def gen_rule(rng: random.Random) -> op.PermissionRule:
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
    return op.PermissionRule(
        effect=rng.choices(["allow", "deny", "Allow"], weights=[68, 30, 2])[0],
        actions=actions,
        principal=principal,
        collection=rng.choices([None, "notes", "tasks"], weights=[25, 55, 20])[0],
        object_id=None if rng.random() < 0.93 else "obj1",
        row_filter={field: gen_expected(rng) for field in rng.sample(FIELDS, keys)},
        valid_from=None if rng.random() < 0.82 else rng.choice(STAMPS),
        expires_at=None if rng.random() < 0.82 else rng.choice(STAMPS),
    )


def gen_policy(rng: random.Random) -> op.PermissionPolicy:
    mode = rng.choices(
        ["role_based", "private", "public", "registered", "subscription", "password", "ROLE_BASED", "bogus"],
        weights=[50, 15, 7, 7, 7, 7, 4, 3])[0]
    user_roles = {user: _subset(rng, ["sales", "editor", "admin"], 2) for user in ("u1", "u2", "") if rng.random() < 0.25}
    admin_roles = rng.choices([("admin", "superuser"), ("editor",), ()], weights=[85, 10, 5])[0]
    return op.PermissionPolicy(
        access_mode=mode, user_roles=user_roles, admin_roles=admin_roles,
        rules=tuple(gen_rule(rng) for _ in range(rng.randint(0, 7))),
    )


def gen_subject(rng: random.Random) -> op.PermissionSubject | None:
    if rng.random() < 0.02:
        return None
    roll = rng.random()
    user_id: Any = None if roll < 0.15 else "" if roll < 0.20 else 2 if roll < 0.21 else rng.choice(["u1", "u2", "u3", "None", "x"])
    roles = tuple(r for r, chance in (("sales", 0.3), ("editor", 0.3), ("admin", 0.04), ("superuser", 0.02)) if rng.random() < chance)
    shared = {c: _subset(rng, POOL, 4) for c in COLLECTIONS if rng.random() < 0.4}
    return op.PermissionSubject(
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


def _outcome(fn) -> tuple:
    try:
        return ("rows", tuple(fn()))
    except Exception as exc:  # noqa: BLE001 - an engine error is part of the behaviour being compared
        return ("raised", type(exc).__name__, str(exc))


def compare(case: Case, pinned: bool) -> tuple[bool, tuple, tuple, Plan]:
    """(same?, slow outcome, pushdown outcome, plan). Checks always run at T0; the planner is
    told T0 (`pinned`) or told nothing (conservative)."""
    kwargs = dict(policy=case.policy, collection=case.collection, now=T0)
    slow = _outcome(lambda: visible_slow(case.records, case.subject, case.action, **kwargs))
    index = FieldIndex(case.records)
    plan = plan_candidates(case.subject, case.action, policy=case.policy, collection=case.collection,
                           index=index, now=T0 if pinned else None)
    fast = _outcome(lambda: visible_pushdown(
        case.records, case.subject, case.action, index=index, plan_now=T0 if pinned else None, **kwargs)[0])
    return slow == fast, slow, fast, plan


def minimize(case: Case, pinned: bool) -> Case:
    """Greedy shrink: drop rules, rows, filter keys and row fields while the mismatch survives."""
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
            for attr in ("valid_from", "expires_at"):
                if getattr(rule, attr) is not None:
                    smaller = dataclasses.replace(rule, **{attr: None})
                    rules = case.policy.rules[:i] + (smaller,) + case.policy.rules[i + 1:]
                    trial = dataclasses.replace(case, policy=dataclasses.replace(case.policy, rules=rules))
                    if differs(trial):
                        case, rule, changed = trial, smaller, True
        for i, record in enumerate(case.records):
            for key in list(record):
                smaller_record = {k: v for k, v in record.items() if k != key}
                trial = dataclasses.replace(case, records=case.records[:i] + [smaller_record] + case.records[i + 1:])
                if differs(trial):
                    case, record, changed = trial, smaller_record, True
        if case.subject is not None:
            for attr, blank in (("roles", ()), ("subscriptions", ()), ("project_ids", ()), ("owned_project_ids", ()),
                                ("writable_project_ids", ()), ("shared_records", {}), ("writable_shared_records", {}),
                                ("account_id", None)):
                if getattr(case.subject, attr) != blank:
                    trial = dataclasses.replace(case, subject=dataclasses.replace(case.subject, **{attr: blank}))
                    if differs(trial):
                        case, changed = trial, True
    return case


def describe(case: Case, pinned: bool) -> str:
    same, slow, fast, plan = compare(case, pinned)
    rules = "\n".join(
        f"      {r.effect} {r.principal} {sorted(r.actions)} collection={r.collection!r} object_id={r.object_id!r} "
        f"row_filter={dict(r.row_filter)!r} valid_from={r.valid_from!r} expires_at={r.expires_at!r}"
        for r in case.policy.rules)
    return (
        f"    planner told the time: {pinned}; action={case.action!r} collection={case.collection!r}\n"
        f"    policy: access_mode={case.policy.access_mode!r} admin_roles={case.policy.admin_roles!r} "
        f"user_roles={dict(case.policy.user_roles)!r}\n{rules}\n"
        f"    subject: {case.subject!r}\n    records: {case.records!r}\n"
        f"    slow     -> {slow}\n    pushdown -> {fast}\n    plan     -> {plan}")


def fuzz(cases: int, seed: int, *, stop_at_first: bool = False, quiet: bool = False,
         rule_source=None, fields: Sequence[str] | None = None) -> dict:
    """Run `cases` distinct (subject, action, policy, collection, records) comparisons, each
    against BOTH planner time modes."""
    rng = random.Random(seed)
    stats = {"cases": 0, "policies": 0, "mismatches": 0, "fallback": 0, "indexed": 0, "empty_plan": 0,
             "slow_raised": 0, "none_visible": 0, "some_visible": 0, "all_visible": 0,
             "rows": 0, "candidates": 0, "visible_in_indexed": 0, "rows_in_indexed": 0, "first": None}
    started = time.perf_counter()
    while stats["cases"] < cases:
        policy = rule_source(rng) if rule_source else gen_policy(rng)
        if fields is None:
            records = [gen_record(rng) for _ in range(rng.choice([0, 1, 2, 5, 8, 12, 20, 30]))]
        else:
            records = [{f: rng.choice(POOL) for f in fields if rng.random() < 0.8}
                       for _ in range(rng.choice([0, 3, 10, 25]))]
        if records and rng.random() < 0.15:
            records.append(dict(rng.choice(records)))                    # duplicate row, duplicate id
        stats["policies"] += 1
        for _ in range(6):
            subject = gen_subject(rng)
            action = rng.choices(["read", "update", "delete", "create", "execute", "READ", "share"],
                                 weights=[55, 12, 8, 5, 8, 6, 6])[0]
            collection = rng.choices(["notes", "tasks", None], weights=[70, 25, 5])[0]
            if rule_source:
                names = sorted({r.collection for r in policy.rules if r.collection})
                collection = rng.choice(names)
            case = Case(policy, subject, action, collection, records)
            stats["cases"] += 1
            for pinned in (True, False):
                same, slow, _fast, plan = compare(case, pinned)
                if not same:
                    stats["mismatches"] += 1
                    if stats["first"] is None:
                        stats["first"] = (case, pinned, stats["cases"])
                    if stop_at_first:
                        return stats
            # shape of the case, counted once (conservative-mode plan)
            if slow[0] == "raised":
                stats["slow_raised"] += 1
            else:
                seen = len(slow[1])
                stats["none_visible" if seen == 0 else "all_visible" if seen == len(records) else "some_visible"] += 1
                stats["rows"] += len(records)
                if plan.positions is None:
                    stats["fallback"] += 1
                else:
                    stats["indexed"] += 1
                    stats["empty_plan"] += not plan.positions
                    stats["candidates"] += len(plan.positions)
                    stats["visible_in_indexed"] += seen
                    stats["rows_in_indexed"] += len(records)
    stats["seconds"] = time.perf_counter() - started
    if not quiet:
        print(f"  {stats['cases']} cases ({stats['policies']} random policies x 6 subjects/actions), each compared in both "
              f"planner time modes = {stats['cases'] * 2} comparisons, {stats['seconds']:.0f}s, seed {seed}")
        print(f"  MISMATCHES: {stats['mismatches']}")
        print(f"  slow path raised (unknown operator etc.; pushdown must raise the same): {stats['slow_raised']}")
        print(f"  visible set was empty / partial / everything: {stats['none_visible']} / {stats['some_visible']} / {stats['all_visible']}")
        print(f"  planner: indexed {stats['indexed']} (of which zero candidates {stats['empty_plan']}), fell back to all rows {stats['fallback']}")
        if stats["rows_in_indexed"]:
            print(f"  in indexed plans: {stats['rows_in_indexed']} rows -> {stats['candidates']} candidates checked "
                  f"-> {stats['visible_in_indexed']} visible")
        if stats["first"]:
            case, pinned, at = stats["first"]
            print(f"  first mismatch at case {at}, minimized:")
            print(describe(minimize(case, pinned), pinned))
    return stats


def corpus_policy_source():
    """Policies drawn from every rule that ships in packages/*/permissions/*.json."""
    import json

    shipped: list[op.PermissionRule] = []
    for path in sorted((REPO / "packages").glob("*/permissions/*.json")):
        payload = json.loads(path.read_text())
        for raw in payload.get("rules", []) if isinstance(payload, dict) else []:
            shipped.append(op.rule_from_dict(raw))
    fields = sorted({key for rule in shipped for key in rule.row_filter} | set(OWNER_FIELDS) | {"id"})
    by_collection: dict[str, list[op.PermissionRule]] = {}
    for rule in shipped:
        if rule.collection:
            by_collection.setdefault(rule.collection, []).append(rule)
    filtered = [name for name, rules in by_collection.items() if any(r.row_filter for r in rules)]

    coverage = _corpus_coverage(shipped, by_collection)

    def source(rng: random.Random) -> op.PermissionPolicy:
        # every shipped rule for a few collections (always at least one with a row filter),
        # plus the collection-less rules, in shipped order
        names = set(rng.sample(sorted(by_collection), 3)) | {rng.choice(filtered)}
        rules = tuple(r for r in shipped if r.collection in names or r.collection is None)
        mode = rng.choices(["role_based", "private", "public"], weights=[80, 15, 5])[0]
        return op.PermissionPolicy(access_mode=mode, rules=rules)

    return source, fields, len(shipped), len(by_collection), coverage


def _corpus_coverage(shipped, by_collection) -> str:
    """With every shipped rule installed at once: for which collections would a READ list be planned?"""
    policy = op.PermissionPolicy(access_mode="role_based", rules=tuple(shipped))
    lines = []
    for label, subject in (("a signed-in user with no roles", op.PermissionSubject(user_id="u1")),
                           ("an anonymous visitor", op.PermissionSubject.anonymous())):
        indexed, empty, fallback = [], [], []
        for name in sorted(by_collection):
            plan = plan_candidates(subject, "read", policy=policy, collection=name, index=FieldIndex([]))
            (fallback if plan.positions is None else indexed).append(name)
        lines.append(f"  {label}: {len(indexed)} of {len(by_collection)} collections planned from the index, "
                     f"{len(fallback)} fall back to all rows (an unfiltered allow rule: the subject sees everything there)")
    return "\n".join(lines)


MUTANTS = {
    "no_owner_fallback": "forget that an owned row is allowed with no rule",
    "owner_one_key": "treat only owner_id (not user_id / created_by) as ownership",
    "empty_string": "treat eq against an empty string like eq against nothing (\"\" is an ordinary value: it matches an empty field)",
    "in_scalar": "treat `in` with a scalar value as matching nothing (a scalar is a set of one)",
    "raw_key": "index a field under its raw value instead of str(value) (the engine compares strings)",
    "ne_as_eq": "index `ne` as if it were `eq`",
    "time_prune": "prune rules by their time window at plan time without being told the check time",
    "deny_ignores_window": "let a deny rule with a time window short-circuit to zero rows",
    "no_mode_probe": "ignore access modes that allow without rules",
    "first_rule_only": "stop at the first matching allow rule, as the engine does per row",
}


def cmd_mutants(seed: int) -> bool:
    killed = 0
    for name, what in MUTANTS.items():
        SABOTAGE.add(name)
        try:
            stats = fuzz(40000, seed, stop_at_first=True, quiet=True)
        finally:
            SABOTAGE.discard(name)
        if stats["mismatches"]:
            killed += 1
            print(f"  caught after {stats['first'][2]:>6} cases   {name}: {what}")
        else:
            print(f"  NOT CAUGHT in 40000 cases   {name}: {what}")
    print(f"  {killed}/{len(MUTANTS)} deliberate planner bugs detected by the fuzz")
    return killed == len(MUTANTS)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", nargs="?", default="all", choices=["all", "seeded", "lifecycle", "fuzz", "corpus", "mutants"])
    parser.add_argument("--users", default="1000,3000")
    parser.add_argument("--sample", type=int, default=120, help="seeded: how many users to compare")
    parser.add_argument("--cases", type=int, default=200000)
    parser.add_argument("--seed", type=int, default=20261128)
    args = parser.parse_args()
    ok = True
    drift = engine_drift()
    print(f"engine drift tripwire: {drift or 'none'}")
    if args.command in ("all", "fuzz"):
        print("\nfuzz: random policies, subjects and records")
        ok = fuzz(args.cases, args.seed)["mismatches"] == 0 and ok
    if args.command in ("all", "corpus"):
        source, fields, rules, collections, coverage = corpus_policy_source()
        print(f"\ncorpus: the {rules} rules shipped in packages/ ({collections} collections), random subjects and records")
        print(coverage)
        ok = fuzz(max(args.cases // 10, 1000), args.seed + 1, rule_source=source, fields=fields)["mismatches"] == 0 and ok
    if args.command in ("all", "mutants"):
        print("\nmutants: each deliberate planner bug must be caught")
        ok = cmd_mutants(args.seed) and ok
    if args.command in ("all", "lifecycle"):
        print("\nlifecycle: the index hangs off the records cache entry")
        ok = cmd_lifecycle() and ok
    if args.command in ("all", "seeded"):
        ok = cmd_seeded([int(x) for x in args.users.split(",")], args.sample) and ok
    print(f"\n{'ALL EQUIVALENT' if ok else 'FAILURES ABOVE'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
