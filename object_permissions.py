"""Permission primitives for DBBASIC objects and collections.

The object server owns authorization. Scroll can edit and preview permissions,
but clients should not be trusted to enforce them.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import re
from dataclasses import dataclass, field, replace
import os
from datetime import datetime, timezone
from typing import Any, Collection, Iterable, Iterator, Mapping, NamedTuple

from object_namespace import parse_user_object_id

PUBLIC_USER_ID = "public"

# Query/filter operator vocabulary (plan/vocabulary/58-query-filter-spec.md).
# `eq` is the implicit default everywhere a filter condition omits an
# operator (a bare literal or $-variable, the pre-existing row-filter/
# transition-guard shape). The others are additive: `record_matches_filter`
# below is the ONE evaluator for all of it -- row filters, transition
# guards, and 58's field filters all reuse it rather than each carrying
# their own condition matcher.
FILTER_OPERATORS = frozenset({"eq", "ne", "in", "gte", "lte", "gt", "lt"})
_ORDERED_FILTER_OPERATORS = frozenset({"gte", "lte", "gt", "lt"})
# The operators whose answer is "the field's value is one of a known set of
# strings" (`_equality_match_values` computes the set). They are the only
# conditions a per-field equality index can answer, so they are the only ones
# the row-filter planner (`plan_row_filter`) narrows on. One constant, read
# by the evaluator and by the planner: an operator added here without the
# helper being taught its set is a visible mistake in one place, where a
# planner keeping its own list would simply have gone on hiding rows.
_EQUALITY_FILTER_OPERATORS = frozenset({"eq", "in"})

# The record fields that make a subject the owner of a row: `_subject_owns`
# reads them, and so does everything that must find "the rows this user
# owns" without asking the engine about every row (`plan_row_filter`).
OWNER_KEYS = ("owner_id", "user_id", "created_by")

# The principal of a rule that is not about a subject at all: a deny rule
# naming it switches the owner fallback off for the rule's actions and
# resource (see `_owner_fallback_opt_out`). It matches nobody in the deny
# and allow passes, and it is refused on an allow rule, where it would
# grant nothing while reading as if it granted something.
OWNER_FALLBACK = "owner_fallback"

READ = "read"
CREATE = "create"
UPDATE = "update"
DELETE = "delete"
EXECUTE = "execute"
SOURCE = "source"
STATE = "state"
LOGS = "logs"
FILES = "files"
VERSIONS = "versions"
ADMIN = "admin"
SHARE = "share"

PUBLIC_READ_ACTIONS = frozenset({READ, EXECUTE})
OWNER_ACTIONS = frozenset({READ, UPDATE, DELETE, EXECUTE, SOURCE, STATE, LOGS, FILES, VERSIONS, SHARE})
ADMIN_ACTIONS = frozenset(
    {READ, CREATE, UPDATE, DELETE, EXECUTE, SOURCE, STATE, LOGS, FILES, VERSIONS, ADMIN, SHARE}
)
ACCESS_MODES = frozenset({"public", "password", "registered", "subscription", "role_based", "private"})
RULE_EFFECTS = frozenset({"allow", "deny", "require"})

# How a policy's rules combine (DRON decision A1): a
# per-policy switch, `"combining": "legacy" | "dron-1"`. A policy without
# the key is `legacy` -- every box that existed before the switch -- so an
# upgrade changes nothing, and an operator switches deliberately.
#
# `legacy` is the engine as it stands. `dron-1` is the combining rule
# DRON decided (AskRobots 7ff96d81): field lists combine by union and a
# deny-list vetoes (A3, _combined_field_lists), the highest schema field
# level wins unless one says hidden (A4, object_field_permissions), and
# there is no implicit owner fallback (A5, _evaluate): an owner gets what a
# rule grants, which is what an `owner` rule is for. Until A5 was built the
# mode was refused at save and a stored dron-1 file was unreadable (503),
# because deciding it with the fallback would have granted owners what the
# operator meant to take away. Switching is deliberate: PUT
# /permissions/policy refuses a change of mode until the operator sends
# back the hash of the report that names what owners lose
# (object_policy_diff.combining_switch_report), and a restore that changes
# the mode is a loosening that needs confirming.
#
# A mode this server does not know is refused at save and makes a stored
# policy unreadable (fail closed), and a policy built in code that names
# one raises wherever it is decided: it is never decided as another mode.
COMBINING_LEGACY = "legacy"
COMBINING_DRON_1 = "dron-1"
COMBINING_MODES = (COMBINING_LEGACY, COMBINING_DRON_1)
COMBINING_AVAILABLE = COMBINING_MODES

# The owner_fallback step's detail under dron-1 (A5): the step is consulted
# only to say it grants nothing.
_NO_OWNER_FALLBACK = "dron-1: no implicit owner fallback"


@dataclass(frozen=True)
class PermissionSubject:
    """The authenticated actor being checked.

    ``project_ids`` are the projects shared with this subject and
    ``writable_project_ids`` narrows that to grants with ``permission ==
    "write"``; both are resolved by the server from grant records before
    checks run — the engine itself stays pure and does no IO.

    ``shared_records`` / ``writable_shared_records`` are the generic
    equivalent for the sharing capability: per-collection sets of record ids
    granted to this subject via ``record_shares`` (any grant, and write
    grants). Resolved collection-aware by ``$shared_records`` /
    ``$writable_shared_records`` in a row filter (the collection being checked
    is threaded in), so a shared task never leaks a same-id row in another
    collection.
    """

    user_id: str | None = None
    account_id: str | None = None
    roles: tuple[str, ...] = ()
    subscriptions: tuple[str, ...] = ()
    project_ids: tuple[str, ...] = ()
    owned_project_ids: tuple[str, ...] = ()
    writable_project_ids: tuple[str, ...] = ()
    shared_records: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    writable_shared_records: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @classmethod
    def anonymous(cls) -> "PermissionSubject":
        return cls()

    @property
    def is_authenticated(self) -> bool:
        return self.user_id is not None

    def with_projects(
        self,
        project_ids: Iterable[str],
        owned_project_ids: Iterable[str] = (),
        writable_project_ids: Iterable[str] = (),
    ) -> "PermissionSubject":
        return replace(
            self,
            project_ids=tuple(project_ids),
            owned_project_ids=tuple(owned_project_ids),
            writable_project_ids=tuple(writable_project_ids),
        )

    def with_shares(
        self,
        shared_records: Mapping[str, Iterable[str]],
        writable_shared_records: Mapping[str, Iterable[str]] | None = None,
    ) -> "PermissionSubject":
        return replace(
            self,
            shared_records={k: tuple(v) for k, v in dict(shared_records).items()},
            writable_shared_records={
                k: tuple(v) for k, v in dict(writable_shared_records or {}).items()
            },
        )


@dataclass(frozen=True)
class PermissionRule:
    """One allow/deny rule.

    Principal values intentionally stay stringly and portable:
    ``public``, ``registered``, ``owner``, ``role:admin``, ``user:42``,
    ``account:acme``, or ``subscription:pro``.
    """

    effect: str
    actions: frozenset[str]
    principal: str
    collection: str | None = None
    object_id: str | None = None
    row_filter: Mapping[str, Any] = field(default_factory=dict)
    fields: frozenset[str] | None = None
    denied_fields: frozenset[str] = field(default_factory=frozenset)
    valid_from: str | None = None
    expires_at: str | None = None
    reason: str = ""
    package: str | None = None
    # A create this rule allows may name ANOTHER user in owner_id: staff
    # entering a record on behalf of a member, donor or patient. Without it a
    # signed-in create may only own its row itself (see
    # check_create_on_behalf). Valid only on an allow that covers create, for
    # a role or a named user (rule_from_dict refuses the rest).
    on_behalf: bool = False
    # Set only by apply_fail_closed (DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS):
    # this stored ALLOW has a serious finding -- a key that would narrow it was
    # dropped -- and grants nothing; every decision skips it. Never read from
    # or written to the policy file (rule_from_dict, rule_to_dict), and not
    # part of a rule's equality: the rule is still the rule the file holds.
    # Meaningless on a deny, which is applied whatever this says.
    not_applied: bool = field(default=False, compare=False)
    # Set only when a stored REQUIRE is read with a serious finding
    # (_mark_broken_requires, run by policy_from_dict): the keys the engine
    # could not read as written. A broken fence must never become no fence,
    # so the engine reads each of these keys the strict way: an unreadable
    # row_filter is one no row meets, an unreadable window is always open,
    # an unreadable principal is everybody, unreadable actions are every
    # action, and an object_id is ignored (the rule fences its collection).
    # Like not_applied: never in the file, not part of equality or the id.
    broken: frozenset[str] = field(default=frozenset(), compare=False)

    def __post_init__(self) -> None:
        if self.on_behalf is not False:
            _check_on_behalf_rule(self)

    @classmethod
    def allow(
        cls,
        principal: str,
        actions: Iterable[str],
        *,
        collection: str | None = None,
        object_id: str | None = None,
        row_filter: Mapping[str, Any] | None = None,
        fields: Iterable[str] | None = None,
        denied_fields: Iterable[str] = (),
        valid_from: str | None = None,
        expires_at: str | None = None,
        reason: str = "",
        on_behalf: bool = False,
    ) -> "PermissionRule":
        return cls(
            effect="allow",
            principal=principal,
            actions=frozenset(actions),
            collection=collection,
            object_id=object_id,
            row_filter=dict(row_filter or {}),
            fields=frozenset(fields) if fields is not None else None,
            denied_fields=frozenset(denied_fields),
            valid_from=valid_from,
            expires_at=expires_at,
            reason=reason,
            on_behalf=on_behalf,
        )

    @classmethod
    def deny(
        cls,
        principal: str,
        actions: Iterable[str],
        *,
        collection: str | None = None,
        object_id: str | None = None,
        row_filter: Mapping[str, Any] | None = None,
        valid_from: str | None = None,
        expires_at: str | None = None,
        reason: str = "",
    ) -> "PermissionRule":
        return cls(
            effect="deny",
            principal=principal,
            actions=frozenset(actions),
            collection=collection,
            object_id=object_id,
            row_filter=dict(row_filter or {}),
            valid_from=valid_from,
            expires_at=expires_at,
            reason=reason,
        )

    @classmethod
    def require(
        cls,
        principal: str,
        actions: Iterable[str],
        *,
        collection: str,
        row_filter: Mapping[str, Any],
        valid_from: str | None = None,
        expires_at: str | None = None,
        reason: str = "",
    ) -> "PermissionRule":
        """A restrictive rule: a row its principal reaches must match
        ``row_filter``, whatever grants it (see _failing_require)."""
        return cls(
            effect="require",
            principal=principal,
            actions=frozenset(actions),
            collection=collection,
            row_filter=dict(row_filter),
            valid_from=valid_from,
            expires_at=expires_at,
            reason=reason,
        )


@dataclass(frozen=True)
class PermissionPolicy:
    """Portable server-side permission state.

    ``roles`` names broad roles such as ``admin`` or ``sales``. ``user_roles``
    assigns users to roles. ``rules`` contains grants and explicit denies.

    ``combining`` is the policy's ``combining`` key as written: None when
    the file has none, which means ``legacy`` (``combining_mode``). It is
    kept as written so a policy round-trips: a file that never had the key
    is saved without it.
    """

    access_mode: str = "role_based"
    roles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    user_roles: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    rules: tuple[PermissionRule, ...] = ()
    admin_roles: tuple[str, ...] = ("admin", "superuser")
    combining: str | None = None


def combining_mode(policy: PermissionPolicy | None) -> str:
    """How ``policy``'s rules combine: ``legacy`` unless it says otherwise."""
    if policy is None or policy.combining is None:
        return COMBINING_LEGACY
    return policy.combining


def decides_dron_1(policy: PermissionPolicy | None) -> bool:
    """Is ``policy`` to be DECIDED under dron-1? The one question every
    place that acts on the mode asks (the engine, check_create_on_behalf,
    subject_reads_every_row, object_field_permissions' levels and write
    check), so a dron-1 policy object can never be half-applied.

    False for legacy (or no policy), True for dron-1. Anything else raises
    ValueError, as the engine always did: a policy built in code that names
    a mode this server does not decide must not be read as legacy by one
    caller and as dron-1 by another. policy_from_dict never builds one.
    (combining_mode is for reporting the mode as written.)"""
    mode = combining_mode(policy)
    if mode == COMBINING_LEGACY:
        return False
    if mode == COMBINING_DRON_1:
        return True
    raise ValueError(f"Permission combining must be one of: {', '.join(COMBINING_MODES)}")


@dataclass(frozen=True)
class PermissionDecision:
    """The result Scroll and the server can explain."""

    allowed: bool
    reason: str
    code: str
    http_status: int
    row_filter: Mapping[str, Any] = field(default_factory=dict)
    fields: frozenset[str] | None = None
    denied_fields: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def allow(
        cls,
        reason: str,
        *,
        row_filter: Mapping[str, Any] | None = None,
        fields: Iterable[str] | None = None,
        denied_fields: Iterable[str] = (),
    ) -> "PermissionDecision":
        return cls(
            True,
            reason,
            "allowed",
            200,
            row_filter=dict(row_filter or {}),
            fields=frozenset(fields) if fields is not None else None,
            denied_fields=frozenset(denied_fields),
        )

    @classmethod
    def deny(
        cls,
        reason: str,
        *,
        code: str = "forbidden",
        http_status: int = 403,
    ) -> "PermissionDecision":
        return cls(False, reason, code, http_status)


# --- the decision, and the trace of how it was reached ---------------------
#
# THE PROBLEM. "Why was this allowed / refused?" had no answer the engine
# could give. A decision carried a reason string -- a rule's `reason`, or a
# fixed phrase -- but not WHICH rule, nor which steps were consulted on the
# way, nor why the rules that did not decide were passed over. A later
# "why" route (admin token only) and audit entries need that, and the only
# answer worth having is one produced by the code that decides: an
# explanation computed beside the decision, by a second walk over the
# rules, is a mirror, and a mirror drifts (see the planner's note below on
# exactly that happening).
#
# THE ANSWER. `_evaluate` is the engine. It walks the steps in their one
# order -- admin role, any matching deny, access mode, the first matching
# allow, owner fallback -- and, when handed a list, records each step it
# consulted: the rule that decided (by stable id and position), or for each
# rule of that effect that names this action and resource, the first test
# it failed. `evaluate_permission` asks for the trace; `check_permission`
# calls the same `_evaluate` with no list, so there is one code path, and a
# trace is built only when one is asked for: the recording is `if steps is
# not None` beside branches the decision already takes.
#
# WHY check_permission does not literally return
# `evaluate_permission(..., trace=False).decision`: that was the first
# version, and it cost +6.8% per call on a three-rule policy (the extra
# keyword call and the result tuple; +1.4% with the 448 shipped rules).
# check_permission runs once per row of a list, so it calls `_evaluate`
# directly instead -- the same function, without the wrapper.
#
# WHAT IS DELIBERATELY NOT HERE. No HTTP route, no audit change and no log
# line: step 1 of the DRON combining work (AskRobots 56d98efe) is "the same
# decisions, now traceable". The route came later and lives elsewhere:
# POST /permissions/why (owner decision A7, admin-only), built by
# object_permission_why from this trace. tests/test_permission_trace.py holds the new
# path to a frozen copy of the old function over every shipped rule and a
# grid of made-up policies.

# "require" is recorded only for a policy that holds a require rule, so the
# trace of every policy without one is what it was before the effect existed.
TRACE_STEPS = ("admin", "deny", "require", "access_mode", "allow", "owner_fallback")

# Why a rule of the step's effect was passed over: the FIRST test it failed,
# in _matching_rule's own order. "action" and "resource" misses are not
# listed one by one (a box has hundreds of rules about other collections);
# a step counts them in `unrelated`.
MISS_REASONS = (
    "not_applied",              # a widened stored allow, skipped to fail closed
    "inactive",                 # outside valid_from / expires_at
    "action",
    "resource",
    "principal",                # the subject is not the rule's principal
    # A deny naming the `owner_fallback` marker is not about any subject, so
    # the deny step never applies it (_principal_matches says no); it is
    # consulted only at the owner fallback step. Listed under its own reason
    # so the deny step does not read as "this subject is not the principal".
    "owner_fallback_marker",
    "row_filter_needs_record",  # a filtered deny or require, asked with no record
    "row_filter",               # the record does not satisfy the row filter
    "row_filter_holds",         # a require whose filter the record satisfies
)


class RuleMiss(NamedTuple):
    """A rule that was consulted and did not decide, and why."""

    rule_id: str
    index: int
    why: str


@dataclass(frozen=True)
class PermissionTraceStep:
    """One step the engine consulted, in order.

    ``outcome`` is ``allowed`` or ``refused`` when this step decided, and
    ``passed`` when it did not (the engine went on to the next step). Exactly
    one step of a trace decides, and it is the trace's ``decided_by``. When no
    step allows, the access mode's refusal stands, so its step reads
    ``refused`` although later steps were consulted after it.
    ``rule_id``/``rule_index`` name the rule that decided, when a rule did.
    ``misses`` lists the rules of this step's effect, for this action and
    resource, that were passed over BEFORE the step decided (the engine stops
    at the first match, so later rules are not consulted); rules for other
    actions or resources are counted in ``unrelated``, not listed.
    ``detail`` is a fixed phrase from the engine (never record data).
    """

    step: str
    outcome: str
    rule_id: str | None = None
    rule_index: int | None = None
    detail: str = ""
    misses: tuple[RuleMiss, ...] = ()
    unrelated: int = 0


@dataclass(frozen=True)
class PermissionTrace:
    """How a decision was reached: the steps consulted, then the outcome."""

    steps: tuple[PermissionTraceStep, ...]
    effect: str                     # "allow" or "deny"
    decided_by: str                 # the step whose answer stands
    rule_id: str | None             # the deciding rule, when a rule decided
    reason: str
    code: str
    http_status: int
    fields: tuple[str, ...] | None
    denied_fields: tuple[str, ...]
    # How the policy's rules combined (combining_mode): "legacy" unless the
    # policy says "dron-1".
    combining: str = COMBINING_LEGACY
    # dron-1 only: the ids of the allow rules whose field lists were
    # combined into ``fields``/``denied_fields``, in policy order (the first
    # is the deciding rule). Empty under legacy, where the deciding rule's
    # lists are the decision's, and left out of trace_to_dict there.
    field_rules: tuple[str, ...] = ()


class PermissionEvaluation(NamedTuple):
    """The decision, and its trace when one was asked for (else None)."""

    decision: PermissionDecision
    trace: PermissionTrace | None


def rule_id(rule: PermissionRule) -> str:
    """A stable id for a rule: ``<source>:<12 hex digits>``.

    DRON 0.1 has no declared rule id (RULE_KEYS), so the id is derived.
    ``source`` is the rule's ``package`` tag, or ``policy`` for a rule an
    operator wrote (untagged). The digits are the start of a SHA-256 over
    the source and the rule as the engine reads it, without ``reason`` and
    ``package`` -- the same content the installer's merge key compares
    (object_packages._rule_merge_key). So:

    - adding, removing or reordering OTHER rules never changes an id; the
      rule's position does change, which is why a trace step carries both;
    - editing a rule's ``reason`` keeps its id; changing what it decides
      (actions, principal, resource, filter, fields, window) makes a new id;
    - the package's fragment file is not part of the id: a rule moved from
      one of a package's files to another is the same rule to the installer
      (retirement is per package), and the stored policy does not record
      the file;
    - identical rules from one source share an id, because they decide
      identically (the duplicate is already a policy warning);
    - only the rule goes in, never a subject or a record, so an id cannot
      carry record data. A rule's own literals are hashed, not shown;
    - ``not_applied`` is not part of the id, so a stored allow that is
      skipped for a widened finding (apply_fail_closed) and the same rule
      applied have one id. That flag is the box's verdict on the rule, set
      at load and never written to the file; it is not part of the rule
      (it is excluded from equality for the same reason). The id names the
      rule the file holds, and the trace says it was skipped (miss reason
      ``not_applied``).
    """
    content = rule_to_dict(rule)
    content.pop("reason", None)
    content.pop("package", None)
    source = rule.package or "policy"
    canonical = json.dumps(
        {"source": f"package:{rule.package}" if rule.package else "policy", "rule": content},
        sort_keys=True, separators=(",", ":"), default=str)
    return f"{source}:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:12]}"


def check_permission(
    subject: PermissionSubject | None,
    action: str,
    *,
    policy: PermissionPolicy | None = None,
    collection: str | None = None,
    object_id: str | None = None,
    record: Mapping[str, Any] | None = None,
    now: datetime | None = None,
) -> PermissionDecision:
    """Return allow/deny/reason for one action.

    If a matching allow rule has a row filter and no record was supplied, the
    decision is allowed with the filter attached so list/query code can apply it.

    The decision is ``evaluate_permission``'s, from the same ``_evaluate``,
    without building a trace.
    """
    return _evaluate(subject, action, policy, collection, object_id, record, now, None, None)


def evaluate_permission(
    subject: PermissionSubject | None,
    action: str,
    *,
    policy: PermissionPolicy | None = None,
    collection: str | None = None,
    object_id: str | None = None,
    record: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    trace: bool = True,
) -> PermissionEvaluation:
    """Decide one action, and (with ``trace``) say how.

    The order is fixed: an admin role allows before any rule is read; any
    matching deny refuses; the access mode may allow; the FIRST matching
    allow grants, and its row filter and field lists are returned; the
    owner fallback may grant unless an ``owner_fallback`` deny switches it
    off; otherwise the access mode's refusal stands. Whether a row is
    allowed does not depend on rule order; under legacy, which allow's
    fields and reason come back does. Under dron-1 the field lists are
    those of every granting allow, combined (_combined_field_lists), and
    the trace names those rules; and there is no owner fallback step that
    grants (A5): its trace step says what legacy would have done.
    """
    if not trace:
        return PermissionEvaluation(
            _evaluate(subject, action, policy, collection, object_id, record, now, None, None), None)
    steps: list[PermissionTraceStep] = []
    decided: list[tuple[str, Any]] = []
    decision = _evaluate(subject, action, policy, collection, object_id, record, now, steps, decided)
    decided_by, rule = decided[0]
    # Under dron-1 the allow step also says whose field lists it combined.
    field_rules = next((tuple(rule_id(r) for r in found) for step, found in decided[1:]
                        if step == "field_rules"), ())
    return PermissionEvaluation(decision, PermissionTrace(
        steps=tuple(steps),
        effect="allow" if decision.allowed else "deny",
        decided_by=decided_by,
        rule_id=rule_id(rule) if rule is not None else None,
        reason=decision.reason,
        code=decision.code,
        http_status=decision.http_status,
        fields=tuple(sorted(decision.fields)) if decision.fields is not None else None,
        denied_fields=tuple(sorted(decision.denied_fields)),
        combining=combining_mode(policy),
        field_rules=field_rules,
    ))


def _evaluate(
    subject: PermissionSubject | None,
    action: str,
    policy: PermissionPolicy | None,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    now: datetime | None,
    steps: list[PermissionTraceStep] | None,
    decided: list[tuple[str, Any]] | None,
) -> PermissionDecision:
    """The engine. With ``steps``/``decided`` lists (both or neither), it
    appends each step consulted and then ``(deciding step, deciding rule)``;
    under dron-1 an allow then appends ``("field_rules", granting rules)``."""
    actor = subject or PermissionSubject.anonymous()
    normalized_action = action.lower()
    explicit_policy = policy is not None
    active_policy = policy or PermissionPolicy(access_mode="public")
    # Raises for a mode this server does not decide (a policy built in
    # code; policy_from_dict never builds one): deciding it as legacy would
    # not be what it says (fail closed).
    dron_1 = decides_dron_1(active_policy)
    roles = _subject_roles(actor, active_policy)
    checked_at = now or datetime.now(timezone.utc)

    if _has_admin_role(roles, active_policy):
        if steps is not None:
            steps.append(PermissionTraceStep("admin", "allowed", detail="the subject holds an admin role"))
            decided.append(("admin", None))
        return PermissionDecision.allow("admin role")
    if steps is not None:
        steps.append(PermissionTraceStep("admin", "passed", detail="no admin role"))

    deny_misses: list[tuple[PermissionRule, str]] | None = [] if steps is not None else None
    explicit_deny = _matching_rule(
        active_policy.rules,
        actor,
        roles,
        normalized_action,
        collection=collection,
        object_id=object_id,
        record=record,
        effect="deny",
        now=checked_at,
        misses=deny_misses,
        owner_objects=dron_1,
    )
    if steps is not None:
        steps.append(_rule_step("deny", "refused" if explicit_deny is not None else "passed",
                                explicit_deny, deny_misses, active_policy.rules,
                                normalized_action, collection, object_id))
    if explicit_deny is not None:
        if decided is not None:
            decided.append(("deny", explicit_deny))
        return PermissionDecision.deny(explicit_deny.reason or "explicit deny")

    require_rules = _require_rules(active_policy.rules)
    if require_rules:
        require_misses: list[tuple[PermissionRule, str]] | None = [] if steps is not None else None
        unmet = _failing_require(
            require_rules, actor, roles, normalized_action,
            collection=collection, object_id=object_id, record=record,
            now=checked_at, misses=require_misses,
        )
        if steps is not None:
            steps.append(_rule_step(
                "require", "refused" if unmet is not None else "passed",
                unmet, require_misses, active_policy.rules,
                normalized_action, collection, object_id,
                detail=(_REQUIRE_UNMET if unmet is not None else "every require rule that applies holds")))
        if unmet is not None:
            if decided is not None:
                decided.append(("require", unmet))
            return PermissionDecision.deny(unmet.reason or _REQUIRE_UNMET)

    mode_decision = _access_mode_decision(
        actor,
        active_policy.access_mode,
        normalized_action,
        collection=collection,
        object_id=object_id,
    )
    if steps is not None:
        steps.append(PermissionTraceStep(
            "access_mode", "allowed" if mode_decision.allowed else "passed",
            detail=f"{active_policy.access_mode}: {mode_decision.reason}"))
    if mode_decision.allowed:
        if decided is not None:
            decided.append(("access_mode", None))
        return mode_decision

    # dron-1 (A3) reads on past the first allow, so it hands _matching_rule
    # an iterator: each call resumes after the rule the last one returned.
    # legacy hands it the tuple, exactly as before.
    allow_pool: Iterable[PermissionRule] = iter(active_policy.rules) if dron_1 else active_policy.rules
    allow_misses: list[tuple[PermissionRule, str]] | None = [] if steps is not None else None
    allow_rule = _matching_rule(
        allow_pool,
        actor,
        roles,
        normalized_action,
        collection=collection,
        object_id=object_id,
        record=record,
        effect="allow",
        now=checked_at,
        misses=allow_misses,
        owner_objects=dron_1,
    )
    granting: tuple[PermissionRule, ...] = ()
    if allow_rule is not None and dron_1:
        granting = _granting_allows(allow_rule, allow_pool, actor, roles, normalized_action,
                                    collection=collection, object_id=object_id, record=record,
                                    now=checked_at, owner_objects=True)
    if steps is not None:
        detail = ("row filter handed back: no record to judge it on"
                  if allow_rule is not None and record is None and allow_rule.row_filter else "")
        if allow_rule is not None and _owner_rule_waits_for_row(
                allow_rule, actor, normalized_action, collection, object_id, record, dron_1=dron_1):
            waits = "owner rule: no record to judge ownership on; each row is decided on its own"
            detail = f"{detail}; {waits}" if detail else waits
        if granting:
            combined = (f"field lists of {len(granting)} granting rule"
                        f"{'s' if len(granting) != 1 else ''} combined (dron-1: union, deny-lists veto)")
            detail = f"{detail}; {combined}" if detail else combined
        steps.append(_rule_step(
            "allow", "allowed" if allow_rule is not None else "passed",
            allow_rule, allow_misses, active_policy.rules,
            normalized_action, collection, object_id, detail=detail))
    if allow_rule is not None:
        if decided is not None:
            decided.append(("allow", allow_rule))
            if granting:
                decided.append(("field_rules", granting))
        if granting:
            fields, denied_fields = _combined_field_lists(granting)
        else:
            fields, denied_fields = allow_rule.fields, allow_rule.denied_fields
        return PermissionDecision.allow(
            allow_rule.reason or f"{allow_rule.principal} rule",
            row_filter=allow_rule.row_filter,
            fields=fields,
            denied_fields=denied_fields,
        )

    fallback = _owner_fallback(
        actor,
        normalized_action,
        object_id=object_id,
        record=record,
        allow_system_public=not explicit_policy or active_policy.access_mode == "public",
    )
    if dron_1:
        # No implicit owner fallback (owner decision A5): an owner gets what
        # a rule grants and nothing else, so the access mode's refusal
        # stands. The trace says what legacy would have done, for the
        # operator asking why (a fixed phrase, never record data).
        if steps is not None:
            would = fallback.allowed and _owner_fallback_opt_out(
                active_policy.rules, actor, normalized_action, collection=collection,
                object_id=object_id, record=record, now=checked_at) is None
            fallback = replace(fallback, reason=(
                f"{_NO_OWNER_FALLBACK}; legacy would have allowed it ({fallback.reason}), "
                "and no rule here grants it" if would else _NO_OWNER_FALLBACK))
    elif fallback.allowed:
        opt_out = _owner_fallback_opt_out(
            active_policy.rules,
            actor,
            normalized_action,
            collection=collection,
            object_id=object_id,
            record=record,
            now=checked_at,
        )
        if opt_out is None:
            if steps is not None:
                steps.append(PermissionTraceStep("owner_fallback", "allowed", detail=fallback.reason))
                decided.append(("owner_fallback", None))
            return fallback
        if steps is not None:
            steps.append(PermissionTraceStep(
                "owner_fallback", "refused", rule_id=rule_id(opt_out),
                rule_index=_rule_index(active_policy.rules, opt_out),
                detail=f"{fallback.reason}, switched off by an owner_fallback deny"))
            decided.append(("owner_fallback", opt_out))
        return PermissionDecision.deny(
            opt_out.reason or "the owner fallback is switched off for this resource"
        )

    if steps is not None:
        steps.append(PermissionTraceStep("owner_fallback", "passed", detail=fallback.reason))
        # No later step allowed, so the access mode's refusal is the answer:
        # its step says so, and every trace has exactly one deciding step.
        for position, step in enumerate(steps):
            if step.step == "access_mode":
                steps[position] = replace(
                    step, outcome="refused",
                    detail=f"{step.detail} (no later step allowed, so this refusal stands)")
        decided.append(("access_mode", None))
    return mode_decision


# --- dron-1 field lists (owner decision A3) ---------------------------------
#
# THE PROBLEM. Under legacy the FIRST matching allow's `fields` and
# `denied_fields` are the decision's. Which fields a person sees then
# depends on rule order: a signed-in support agent matched the `registered`
# rule listed first and never saw the field the `role:support` rule below
# it lists, and moving a rule up or down changed what a whole role could
# read without changing a single grant.
#
# THE ANSWER (dron-1 only). Every allow rule that grants the action on this
# question is read -- the same tests as the first (_matching_rule), resumed
# past it -- and their lists combine: allow-lists by union (no `fields` on
# any of them means every field), `denied_fields` as a veto (any of them
# withholding a field by name withholds it). The owner's decision says
# "union" for field lists and is silent on deny-lists; the veto is the
# reading that gives less access, and it is how A4 reads `hidden`. The row
# filter and reason stay the first granting rule's: whether a row is
# allowed never depended on order. docs/permissions-model.md, "dron-1:
# field lists and field levels", is the full statement.

def _granting_allows(
    first: PermissionRule,
    rest: Iterable[PermissionRule],
    subject: PermissionSubject,
    roles: frozenset[str],
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    now: datetime,
    owner_objects: bool = False,
) -> tuple[PermissionRule, ...]:
    """``first`` and every later allow in ``rest`` (an iterator positioned
    just past ``first``) that grants ``action`` here, in policy order."""
    found = [first]
    while (rule := _matching_rule(rest, subject, roles, action, collection=collection,
                                  object_id=object_id, record=record, effect="allow",
                                  now=now, owner_objects=owner_objects)) is not None:
        found.append(rule)
    return tuple(found)


def _combined_field_lists(
    rules: Iterable[PermissionRule],
) -> tuple[frozenset[str] | None, frozenset[str]]:
    """(fields, denied_fields) of a dron-1 decision granted by ``rules``:
    the union of their allow-lists (None when any has none: every field)
    and the union of their deny-lists, which rule_allows_field applies as a
    veto over the allow-lists."""
    fields: set[str] | None = set()
    denied: set[str] = set()
    for rule in rules:
        if rule.fields is None:
            fields = None
        elif fields is not None:
            fields.update(rule.fields)
        denied.update(rule.denied_fields)
    return (frozenset(fields) if fields is not None else None), frozenset(denied)


def rule_allows_field(decision: PermissionDecision, name: str) -> bool:
    """Do ``decision``'s rule field lists let field ``name`` through?

    THE one test of a field against an allowed decision's ``fields`` /
    ``denied_fields``, in either combining mode (the lists themselves are
    what differs): read redaction (apply_rule_field_lists), the list
    filter's field check (object_server._filterable_field_predicate) and,
    under dron-1, the keys a write may send
    (object_field_permissions.denied_write_fields). A named deny wins over
    an allow-list. Schema field levels are a separate, later test
    (object_field_permissions)."""
    if name in decision.denied_fields:
        return False
    return decision.fields is None or name in decision.fields


def apply_rule_field_lists(record: Mapping[str, Any], decision: PermissionDecision) -> dict[str, Any]:
    """A copy of ``record`` holding only the fields ``rule_allows_field``
    lets through, in the record's order."""
    if decision.fields is None and not decision.denied_fields:
        return dict(record)
    return {key: value for key, value in record.items() if rule_allows_field(decision, key)}


def _rule_index(rules: tuple[PermissionRule, ...], rule: PermissionRule) -> int:
    """The position of this very rule object (identity, not equality: two
    equal rules are two positions)."""
    for index, candidate in enumerate(rules):
        if candidate is rule:
            return index
    return -1


def _rule_step(
    step: str,
    outcome: str,
    rule: PermissionRule | None,
    misses: list[tuple[PermissionRule, str]] | None,
    rules: tuple[PermissionRule, ...],
    action: str,
    collection: str | None,
    object_id: str | None,
    *,
    detail: str = "",
) -> PermissionTraceStep:
    listed: list[RuleMiss] = []
    unrelated = 0
    for missed, why in misses or ():
        if why in ("action", "resource") or not (
                _action_matches(missed, action)
                and _resource_matches(missed, collection=collection, object_id=object_id)):
            unrelated += 1
            continue
        if why == "principal" and missed.principal == OWNER_FALLBACK:
            why = "owner_fallback_marker"
        listed.append(RuleMiss(rule_id(missed), _rule_index(rules, missed), why))
    if rule is None and not detail:
        detail = f"no {step} rule matched"
    return PermissionTraceStep(
        step, outcome,
        rule_id=rule_id(rule) if rule is not None else None,
        rule_index=_rule_index(rules, rule) if rule is not None else None,
        detail=detail, misses=tuple(listed), unrelated=unrelated,
    )


def trace_to_dict(trace: PermissionTrace) -> dict[str, Any]:
    """Return a JSON-compatible trace. ``field_rules`` is written only for
    a trace that is not ``legacy``, so a legacy trace is what it was."""
    payload = {
        "effect": trace.effect,
        "decided_by": trace.decided_by,
        "rule_id": trace.rule_id,
        "reason": trace.reason,
        "code": trace.code,
        "http_status": trace.http_status,
        "fields": list(trace.fields) if trace.fields is not None else None,
        "denied_fields": list(trace.denied_fields),
        "combining": trace.combining,
        "steps": [
            {
                "step": step.step,
                "outcome": step.outcome,
                "rule_id": step.rule_id,
                "rule_index": step.rule_index,
                "detail": step.detail,
                "misses": [miss._asdict() for miss in step.misses],
                "unrelated": step.unrelated,
            }
            for step in trace.steps
        ],
    }
    if trace.combining != COMBINING_LEGACY:
        payload["field_rules"] = list(trace.field_rules)
    return payload


def subject_from_dict(payload: Mapping[str, Any] | None) -> PermissionSubject:
    """Build a subject from JSON-compatible data."""
    if payload is None:
        return PermissionSubject.anonymous()
    if not isinstance(payload, Mapping):
        raise ValueError("Permission subject must be an object")

    return PermissionSubject(
        user_id=_optional_string(payload.get("user_id")),
        account_id=_optional_string(payload.get("account_id")),
        roles=_string_tuple(payload.get("roles", ()), "subject.roles"),
        subscriptions=_string_tuple(payload.get("subscriptions", ()), "subject.subscriptions"),
        project_ids=_string_tuple(payload.get("project_ids", ()), "subject.project_ids"),
        owned_project_ids=_string_tuple(
            payload.get("owned_project_ids", ()), "subject.owned_project_ids"
        ),
        writable_project_ids=_string_tuple(
            payload.get("writable_project_ids", ()), "subject.writable_project_ids"
        ),
    )


def rule_from_dict(payload: Mapping[str, Any]) -> PermissionRule:
    """Build one rule from JSON-compatible data."""
    if not isinstance(payload, Mapping):
        raise ValueError("Permission rule must be an object")

    effect = _required_string(payload, "effect").lower()
    if effect not in RULE_EFFECTS:
        raise ValueError(f"Permission rule effect must be one of: {', '.join(sorted(RULE_EFFECTS))}")

    actions = _string_set(payload.get("actions"), "rule.actions")
    if not actions:
        raise ValueError("Permission rule actions must not be empty")

    principal = _required_string(payload, "principal")
    if principal == OWNER_FALLBACK and effect != "deny":
        raise ValueError(
            "Permission rule principal 'owner_fallback' is only valid on a deny rule: "
            "it switches the owner fallback off and cannot grant anything"
        )
    row_filter = payload.get("row_filter", {})
    if not isinstance(row_filter, Mapping):
        raise ValueError("Permission rule row_filter must be an object")

    fields_payload = payload.get("fields")
    fields = _string_set(fields_payload, "rule.fields") if fields_payload is not None else None
    denied_fields = _string_set(payload.get("denied_fields", ()), "rule.denied_fields")

    on_behalf = payload.get("on_behalf", False)
    if not isinstance(on_behalf, bool):
        # "yes" or 1 would read as a grant to a reviewer and as nothing (or
        # everything) to a parser; only the JSON literal counts.
        raise ValueError("Permission rule on_behalf must be true or false")

    return PermissionRule(
        effect=effect,
        actions=frozenset(actions),
        principal=principal,
        collection=_optional_string(payload.get("collection")),
        object_id=_optional_string(payload.get("object_id")),
        row_filter=dict(row_filter),
        fields=frozenset(fields) if fields is not None else None,
        denied_fields=frozenset(denied_fields),
        valid_from=_optional_string(payload.get("valid_from")),
        expires_at=_optional_string(payload.get("expires_at")),
        reason=_optional_string(payload.get("reason")) or "",
        package=_optional_string(payload.get("package")),
        on_behalf=on_behalf,
    )


# --- what a package may DECLARE (DRON 0.1, dron/dron-permissions.schema.json) ---
#
# rule_from_dict is deliberately forgiving: it also reads the deployment's
# own policy file and every rule a box has recorded, and a box must not stop
# serving because a stored rule carries an old key. A package's rules file
# is different. It is a declaration somebody is about to install, and every
# laxity there was a way to install a rule that does not do what it says:
#
#   - a misspelt `row_filter` was dropped, so the rule covered EVERY row
#     (an allow silently widened);
#   - `"principal": "admin"` (meaning role:admin) matched nobody;
#   - `"$userid"` was read as a literal that never matches, so an allow hid
#     every row and a deny hid none;
#   - `{"is_public": true}` compared "True" with the stored "true";
#   - an unknown operator loaded fine and raised on the first request.
#
# check_rule_declaration refuses all of these at install, before anything
# is written (object_packages._load_permission_fragment). The vocabulary is
# the schema's; tests/test_dron_schema.py holds the two side by side.

RULE_KEYS = frozenset({
    "effect", "principal", "actions", "collection", "object_id", "row_filter",
    "fields", "denied_fields", "valid_from", "expires_at", "on_behalf", "reason",
    # Provenance the installer writes over; tolerated so a rule copied out of
    # a policy file reads back.
    "package",
})
RULE_ACTIONS = ADMIN_ACTIONS | {"*"}
FILTER_VARIABLES = frozenset({
    "$user_id", "$account_id", "$accessible_projects", "$owned_projects",
    "$writable_projects", "$shared_records", "$writable_shared_records",
})
_STATIC_PRINCIPALS = ("public", "registered", "owner", OWNER_FALLBACK)
# What a declared principal may not hold: ECMAScript's WhiteSpace and
# LineTerminator (the DRON regex dialect's \s, object_schemas._PATTERN_SPACE),
# the C0 controls and DEL -- exactly what the DRON schemas' principal pattern
# `[^\s\x00-\x1f\x7f]+` leaves out.
_PRINCIPAL_REFUSED_CHARACTER = re.compile(
    r"[\t\n\x0b\x0c\r \xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff\x00-\x1f\x7f]")
_PRINCIPAL_PREFIXES = ("role:", "user:", "account:", "subscription:")
_DECLARED_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_DECLARED_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_DECLARED_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def did_you_mean(value: str, choices: Iterable[str]) -> str:
    """' (did you mean 'x'?)' for the closest spelling, or ''."""
    match = difflib.get_close_matches(value, sorted(choices), n=1, cutoff=0.6)
    return f" (did you mean {match[0]!r}?)" if match else ""


def check_principal_declaration(principal: Any, *, owner_fallback: bool = True) -> None:
    """Refuse a principal DRON does not define; raise ValueError saying why.

    THE one reading of the principal grammar for declarations: a permission
    rule's ``principal`` (check_rule_declaration) and a transition guard's
    (DRON A6, object_schemas._normalize_transitions) both go through here,
    so a spelling one accepts the other cannot refuse. ``owner_fallback``
    False refuses that marker: it names no subject (it switches the owner
    fallback off), so a guard naming it could only ever refuse."""
    static = _STATIC_PRINCIPALS if owner_fallback else tuple(
        name for name in _STATIC_PRINCIPALS if name != OWNER_FALLBACK)
    if isinstance(principal, str) and (
        principal in static
        or any(principal.startswith(prefix) and len(principal) > len(prefix) for prefix in _PRINCIPAL_PREFIXES)
    ):
        bad = _PRINCIPAL_REFUSED_CHARACTER.search(principal)
        if bad is None:
            return
        # "role:manager " named a role nobody holds and so matched nobody
        # (an allow granted nothing, a guard refused everyone), silently.
        # The JSON Schema refuses it too (dron-permissions.schema.json,
        # dron-collection.schema.json); tests/test_dron_guard_principal.py
        # holds the two to the same answers.
        raise ValueError(
            f"principal {principal!r} holds white space or a control character "
            f"({bad.group()!r} at position {bad.start()}); a name is matched exactly, so "
            "this one would match nobody")
        
    if principal == OWNER_FALLBACK:
        raise ValueError(
            "principal 'owner_fallback' is a deny-only marker that names nobody; a guard "
            "naming it could never be met")
    hint = ""
    if isinstance(principal, str) and principal and ":" not in principal:
        hint = did_you_mean(principal, static) or f" (did you mean 'role:{principal}'?)"
    raise ValueError(
        f"principal {principal!r} is not {', '.join(static)} "
        f"or role:/user:/account:/subscription:<name>{hint}"
    )


def check_rule_declaration(payload: Any) -> None:
    """Refuse a declared rule DRON refuses; raise ValueError naming the key.

    Stricter than rule_from_dict on purpose (see the note above RULE_KEYS):
    unknown keys, unknown actions, principals, operators and $-variables,
    capitalised effects and every value of the wrong type are errors rather
    than something read loosely. The message names the key path inside the
    rule; the caller adds which file and which rule.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("a rule must be an object")
    for key in payload:
        if key not in RULE_KEYS:
            raise ValueError(f"unknown key {key!r}{did_you_mean(str(key), RULE_KEYS)}")
    for key in ("effect", "principal", "actions"):
        if key not in payload:
            raise ValueError(f"'{key}' is required")

    effect = payload["effect"]
    if effect not in RULE_EFFECTS:
        hint = f" (DRON spells it {effect.lower()!r})" if isinstance(effect, str) and effect.lower() in RULE_EFFECTS else ""
        raise ValueError(f"effect {effect!r} is not 'allow', 'deny' or 'require'{hint}")

    check_principal_declaration(payload["principal"])

    actions = payload["actions"]
    if not isinstance(actions, list) or not actions:
        raise ValueError("'actions' must be a non-empty list")
    for action in actions:
        if action not in RULE_ACTIONS:
            hint = did_you_mean(action, RULE_ACTIONS) if isinstance(action, str) else ""
            raise ValueError(f"actions: {action!r} is not an action{hint}")
    if len(set(actions)) != len(actions):
        raise ValueError("actions: an action is listed twice")

    for key in ("collection", "object_id"):
        if key in payload and not (isinstance(payload[key], str) and _DECLARED_NAME_RE.fullmatch(payload[key])):
            raise ValueError(f"{key} {payload[key]!r} is not a name (letters, digits, underscores)")
    for key in ("fields", "denied_fields"):
        if key in payload:
            value = payload[key]
            if not isinstance(value, list) or not all(
                isinstance(item, str) and _DECLARED_FIELD_RE.fullmatch(item) for item in value
            ):
                raise ValueError(f"'{key}' must be a list of field names")
    for key in ("valid_from", "expires_at"):
        if key in payload:
            value = payload[key]
            if not isinstance(value, str) or not _DECLARED_DATE_RE.match(value) or _parse_timestamp(value) is None:
                raise ValueError(
                    f"{key} {value!r} is not an ISO-8601 date or timestamp (an unparseable "
                    "bound makes the rule never apply)"
                )
    if "reason" in payload and not isinstance(payload["reason"], str):
        raise ValueError("'reason' must be text")
    if "package" in payload and not isinstance(payload["package"], str):
        raise ValueError("'package' must be text")
    if "on_behalf" in payload and not isinstance(payload["on_behalf"], bool):
        raise ValueError("on_behalf must be true or false")
    if "row_filter" in payload:
        check_row_filter_declaration(payload["row_filter"], where="row_filter")
    if effect == "require":
        _check_require_declaration(payload)


_REQUIRE_NEEDS_FILTER = ("a require rule needs a row_filter naming what every row must match "
                         "(without one it holds for every row and refuses nothing)")
_REQUIRE_NEEDS_COLLECTION = "a require rule must name the collection whose rows it fences"


def _check_require_declaration(payload: Mapping[str, Any]) -> None:
    """A require rule in the one shape that means something.

    - a row_filter that tests something: a require with none holds for
      every row and refuses nothing, which reads as a fence and is not one;
    - a collection, and no object_id: objects have no rows, and an object
      check is asked with no record, so a filtered require on an object
      would wait for a row that never comes -- a fence that never applies;
    - no fields or denied_fields: a require never grants, so it has no
      field list to give; a list would read as hiding fields and the engine
      judges the whole row (the trap a deny with `fields` already is);
    - no on_behalf (it is an allow's grant) and not the owner_fallback
      marker (a deny's switch).

    Time windows are allowed, as on a deny: "until the audit closes, staff
    see only this quarter's rows" is a fence with an end."""
    if payload.get("principal") == OWNER_FALLBACK:
        raise ValueError("principal 'owner_fallback' is only valid on a deny rule, not on a require")
    row_filter = payload.get("row_filter")
    if not isinstance(row_filter, Mapping) or not row_filter:
        raise ValueError(_REQUIRE_NEEDS_FILTER)
    if "object_id" in payload:
        raise ValueError(
            "a require rule is about rows, so it names a collection, not an object_id "
            "(an object has no row for its filter to judge, so it would never apply)")
    if "collection" not in payload:
        raise ValueError(_REQUIRE_NEEDS_COLLECTION)
    for key in ("fields", "denied_fields"):
        if key in payload:
            raise ValueError(
                f"'{key}' is not allowed on a require rule: a require never grants, so it has no "
                "field list; the engine judges the whole row")
    if payload.get("on_behalf"):
        raise ValueError("on_behalf is only valid on an allow rule")


def check_row_filter_declaration(row_filter: Any, *, where: str) -> None:
    """Refuse a declared row filter outside DRON's row-filter language.

    `where` is the key path for the message ("row_filter")."""
    if not isinstance(row_filter, Mapping):
        raise ValueError(f"{where} must be an object of field: test")
    for name, test in row_filter.items():
        at = f"{where}.{name}"
        if not isinstance(name, str) or not _DECLARED_FIELD_RE.fullmatch(name):
            raise ValueError(f"{where}: {name!r} is not a field name")
        if isinstance(test, list):
            if not test:
                raise ValueError(f"{at}: an empty list of conditions")
            for index, condition in enumerate(test):
                if not isinstance(condition, Mapping):
                    raise ValueError(
                        f"{at}[{index}]: a list holds conditions like "
                        '{"op": "gte", "value": ...}; for one of several values use {"op": "in", "value": [...]}'
                    )
                _check_filter_condition(condition, where=f"{at}[{index}]")
        elif isinstance(test, Mapping):
            _check_filter_condition(test, where=at)
        else:
            _check_filter_operand(test, where=at)


def _check_filter_operand(value: Any, *, where: str) -> None:
    if isinstance(value, bool):
        raise ValueError(
            f"{where}: {value!r} is not a filter value: stored booleans are the text "
            f'"true" and "false", so write "{str(value).lower()}"'
        )
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError(f"{where}: {value!r} is not a finite number")
        return
    if not isinstance(value, str):
        raise ValueError(f"{where}: {value!r} is not a string, number or $-variable")
    if value.startswith("$") and value not in FILTER_VARIABLES:
        raise ValueError(
            f"{where}: {value!r} is not a $-variable{did_you_mean(value, FILTER_VARIABLES)} "
            "(any other text starting with $ would be compared literally and never match)"
        )


def _check_filter_condition(condition: Mapping[str, Any], *, where: str) -> None:
    for key in condition:
        if key not in ("op", "value"):
            raise ValueError(f"{where}: unknown key {key!r}{did_you_mean(str(key), ('op', 'value'))}")
    op = condition.get("op")
    if op not in FILTER_OPERATORS:
        hint = did_you_mean(op, FILTER_OPERATORS) if isinstance(op, str) else ""
        raise ValueError(f"{where}: op {op!r} is not one of {', '.join(sorted(FILTER_OPERATORS))}{hint}")
    if "value" not in condition:
        raise ValueError(f"{where}: op {op!r} needs a value")
    value = condition["value"]
    if op == "in":
        if isinstance(value, str) and value in FILTER_VARIABLES:
            return
        if not isinstance(value, list) or not value:
            raise ValueError(f"{where}: op 'in' needs a non-empty list or a set-valued $-variable")
        for index, item in enumerate(value):
            _check_filter_operand(item, where=f"{where}.value[{index}]")
        return
    if value is None:
        if op == "ne":
            return
        raise ValueError(f"{where}: op {op!r} with null matches no row")
    _check_filter_operand(value, where=f"{where}.value")


# --- what an operator may SAVE as the deployment's policy ---------------------
#
# The deployment policy (data/permissions/policy.json, dron/dron-policy.schema
# .json) has two moments, held to different standards:
#
#   - SAVING it (PUT /permissions/policy, object_permission_store.replace_
#     policy) is a new write by an operator, so it is held to DRON the way a
#     package's rules file is: the same check_rule_declaration for every rule
#     the operator wrote, plus the policy's own keys. Rules already in the
#     stored policy are not re-judged (see policy_declaration_problems), so a
#     policy the server produced saves back -- unless the stored file holds a
#     serious finding the save would write back widened (widened_findings_kept).
#   - READING the stored file stays lenient (policy_from_dict, rule_from_
#     dict): a box never stops serving, and never changes a decision, over
#     its own file. stored_policy_findings says what the engine is doing with
#     each such mistake, for /admin/status, /permissions/status, /permissions/
#     unshipped and the startup log.
#   - One thing an operator can switch on (off by default):
#     DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS makes a stored ALLOW with a
#     serious finding grant nothing (apply_fail_closed, applied by
#     object_permission_store.load_policy). Deny rules are never touched; the
#     deny side is the owner's open decision (docs/dron.md).

POLICY_KEYS = frozenset({"$schema", "access_mode", "combining", "roles", "user_roles", "admin_roles", "rules"})

# Keys that NARROW an allow rule: dropping one (a misspelling the engine
# ignores) makes the allow apply more widely than written. What it then does:
_NARROWING_RULE_KEYS = {
    "row_filter": "to every row, not only the rows the filter was meant to pick",
    "collection": "to every collection",
    "object_id": "to every object",
    "fields": "to every field of a row",
    "denied_fields": "without hiding any field",
    "valid_from": "from now on, not from the date given",
    "expires_at": "for ever, not until the date given",
}
_PROBE_RULE = {"effect": "allow", "principal": "public", "actions": ["read"]}
# The minimal require rule DRON accepts, to probe a require rule's keys on.
_PROBE_REQUIRE_RULE = {"effect": "require", "principal": "public", "actions": ["read"],
                       "collection": "probe", "row_filter": {"id": "probe"}}
_NAMES_ARE = "letters, digits and underscores"


class PolicyDeclarationError(ValueError):
    """A policy an operator is saving that DRON refuses. `problems` holds one
    dict per mistake: index (the rule's position, None for the policy's own
    keys), package (the rule's tag or None), key and message."""

    def __init__(self, problems: list[dict[str, Any]]):
        self.problems = problems
        shown = "; ".join(_problem_text(problem) for problem in problems[:5])
        more = f"; and {len(problems) - 5} more" if len(problems) > 5 else ""
        super().__init__(
            f"Permission policy refused, nothing was saved: {shown}{more}. "
            "A saved policy is held to DRON (dron/dron-policy.schema.json, docs/dron.md)."
        )


def _problem_text(problem: Mapping[str, Any]) -> str:
    return f"{_where(problem)}: {problem['message']}"


def _where(problem: Mapping[str, Any]) -> str:
    if problem.get("index") is None:
        return "policy" if not problem.get("key") else f"policy key {problem['key']!r}"
    package = f" (package {problem['package']})" if problem.get("package") else ""
    return f"rule {problem['index']}{package}"


def rule_declaration_problems(payload: Any) -> list[tuple[str, str]]:
    """(key, message) for every key of one rule that check_rule_declaration
    refuses; empty exactly when check_rule_declaration accepts the rule.

    Each key is checked alone (on an otherwise minimal rule) by the very
    same check, so a rule with several mistakes reports each of them rather
    than the first."""
    if not isinstance(payload, Mapping):
        return [("", "a rule must be an object")]
    problems: list[tuple[str, str]] = []
    for key in ("effect", "principal", "actions"):
        if key not in payload:
            problems.append((key, f"'{key}' is required"))
    base = _PROBE_RULE
    if payload.get("effect") == "require":
        # A require's keys are probed on a require, so a key that is wrong
        # only on one ("fields") is named, and the two it cannot do without
        # are named when they are missing.
        base = _PROBE_REQUIRE_RULE
        if "row_filter" not in payload:
            problems.append(("row_filter", _REQUIRE_NEEDS_FILTER))
        if "collection" not in payload:
            problems.append(("collection", _REQUIRE_NEEDS_COLLECTION))
    for key, value in payload.items():
        probe = {**base, key: value}
        try:
            check_rule_declaration(probe)
        except ValueError as exc:
            problems.append((str(key), str(exc)))
    if not problems:
        try:
            check_rule_declaration(payload)
        except ValueError as exc:  # a check across keys, if one is ever added
            problems.append(("", str(exc)))
    return problems


def _policy_key_problems(payload: Mapping[str, Any]) -> list[tuple[str, str]]:
    """(key, message) for the policy's own keys (everything but the rules)."""
    problems: list[tuple[str, str]] = []
    for key in payload:
        if key not in POLICY_KEYS:
            problems.append((str(key), f"unknown key {key!r}{did_you_mean(str(key), POLICY_KEYS)}"))
    if "$schema" in payload and not isinstance(payload["$schema"], str):
        problems.append(("$schema", "'$schema' must be text"))
    if "access_mode" in payload and payload["access_mode"] not in ACCESS_MODES:
        mode = payload["access_mode"]
        hint = did_you_mean(mode, ACCESS_MODES) if isinstance(mode, str) and mode else ""
        problems.append(("access_mode", f"access_mode {mode!r} is not one of "
                                        f"{', '.join(sorted(ACCESS_MODES))}{hint}"))
    if "combining" in payload:
        combining = payload["combining"]
        if combining not in COMBINING_AVAILABLE:
            hint = did_you_mean(combining, COMBINING_MODES) if isinstance(combining, str) and combining else ""
            problems.append(("combining", f"combining {combining!r} is not one of "
                                          f"{', '.join(COMBINING_MODES)}{hint}"))
    roles = payload.get("roles", {})
    if not isinstance(roles, Mapping) or not all(
        isinstance(name, str) and name and isinstance(meta, Mapping) for name, meta in roles.items()
    ):
        problems.append(("roles", "'roles' must be an object of role name: {display metadata}"))
    user_roles = payload.get("user_roles", {})
    if not isinstance(user_roles, Mapping):
        problems.append(("user_roles", "'user_roles' must be an object of user id: [role names]"))
    else:
        bad = sum(1 for user, held in user_roles.items() if not (
            isinstance(user, str) and user and _is_name_list(held)))
        if bad:
            problems.append(("user_roles", f"{bad} user(s) have roles that are not a list of "
                                           "role names, each written once as text"))
    if "admin_roles" in payload and not _is_name_list(payload["admin_roles"]):
        problems.append(("admin_roles", "'admin_roles' must be a list of role names, each written once as text"))
    rules = payload.get("rules", [])
    if not isinstance(rules, list):
        problems.append(("rules", "'rules' must be a list"))
    return problems


def _is_name_list(value: Any) -> bool:
    return (isinstance(value, list) and all(isinstance(item, str) and item for item in value)
            and len(set(value)) == len(value))


def canonical_rule_key(payload: Any) -> str | None:
    """The rule as the engine reads it, as one comparable string, or None
    when the engine cannot read it. Two rules with the same key decide the
    same things."""
    try:
        rule = rule_from_dict(payload)
    except (ValueError, TypeError):
        return None
    return json.dumps(rule_to_dict(rule), sort_keys=True, separators=(",", ":"), default=str)


def policy_declaration_problems(
    payload: Any,
    *,
    stored_rules: Iterable[Any] = (),
) -> list[dict[str, Any]]:
    """Every mistake in a policy an operator is saving that DRON refuses.

    `stored_rules` are the rules of the policy being replaced, as stored. A
    rule the engine reads exactly as it reads one of them (same canonical_
    rule_key) is not judged again: it is not something the operator just
    wrote, and the save must not fail over it -- GET /permissions/policy then
    PUT back unchanged passes this check, on a box carrying package rules
    from an older release as much as on a new one (a serious finding kept
    widened is refused separately: widened_findings_kept). Such a rule is reported at
    read instead (stored_policy_findings). A rule carrying a key the engine
    does not know is always judged: saving it would drop the key silently,
    which is the mistake this check exists for.
    """
    if not isinstance(payload, Mapping):
        return [{"index": None, "package": None, "key": "", "message": "a policy must be an object"}]
    problems = [
        {"index": None, "package": None, "key": key, "message": message}
        for key, message in _policy_key_problems(payload)
    ]
    rules = payload.get("rules", [])
    if not isinstance(rules, list):
        return problems
    kept = {key for key in (canonical_rule_key(rule) for rule in stored_rules) if key is not None}
    for index, rule in enumerate(rules):
        if (isinstance(rule, Mapping) and set(rule) <= RULE_KEYS
                and canonical_rule_key(rule) in kept):
            continue
        package = rule.get("package") if isinstance(rule, Mapping) else None
        for key, message in rule_declaration_problems(rule):
            problems.append({
                "index": index,
                "package": package if isinstance(package, str) else None,
                "key": key,
                "message": message,
            })
    return problems


def check_policy_declaration(payload: Any, *, stored_rules: Iterable[Any] = ()) -> None:
    """Raise PolicyDeclarationError (a ValueError) for a policy an operator
    may not save; see policy_declaration_problems."""
    problems = policy_declaration_problems(payload, stored_rules=stored_rules)
    if problems:
        raise PolicyDeclarationError(problems)


class WidenedRuleKeptError(PolicyDeclarationError):
    """A save that would write a serious stored finding back in its widened
    form. `problems` holds the findings (index, package, key, message,
    today, fix, serious), indexes as in the STORED policy."""

    def __init__(self, findings: list[dict[str, Any]]):
        self.problems = findings
        shown = "; ".join(f"{finding_text(f)}" for f in findings[:5])
        more = f"; and {len(findings) - 5} more" if len(findings) > 5 else ""
        ValueError.__init__(
            self,
            "Permission policy refused, nothing was saved: the stored policy has a mistake that "
            f"lets it allow more than written, and this save would write it back as meant: {shown}{more}. "
            "Fix or remove that rule in the same save (GET /permissions/status lists it); "
            "nothing else in the save is refused for it.",
        )


def widened_findings_kept(stored_payload: Any, incoming_payload: Any) -> list[dict[str, Any]]:
    """The serious findings of the stored policy that a save of
    `incoming_payload` would write back in the form the engine reads them
    today -- which would turn "a typo nobody decided" into "written", and
    erase the report.

    - a rule finding is kept when an incoming rule reads (canonical_rule_
      key) exactly as the stored rule reads now: the widened form;
    - a finding about an ignored policy key (`rulez`, `admin_role`) is kept
      when the incoming key it was meant as holds what the engine reads
      today (no rules from it; the default admin roles).

    Fixing or removing the rule, or saving a policy whose stored file has no
    serious finding, returns []. Non-serious findings never count.
    """
    serious = [f for f in stored_policy_findings(stored_payload) if f["serious"]]
    if not serious or not isinstance(incoming_payload, Mapping):
        return []
    incoming_rules = incoming_payload.get("rules", [])
    incoming_keys = {canonical_rule_key(rule) for rule in incoming_rules} if isinstance(incoming_rules, list) else set()
    stored_policy = policy_from_dict(stored_payload)
    kept = []
    for finding in serious:
        if finding["index"] is not None:
            if canonical_rule_key(stored_payload["rules"][finding["index"]]) in incoming_keys:
                kept.append(finding)
            continue
        meant = difflib.get_close_matches(finding["key"], sorted(POLICY_KEYS), n=1, cutoff=0.6)
        if meant == ["rules"]:
            today = sorted(json.dumps(rule_to_dict(rule), sort_keys=True) for rule in stored_policy.rules)
            try:
                incoming = sorted(json.dumps(rule_to_dict(rule_from_dict(rule)), sort_keys=True)
                                  for rule in incoming_rules)
            except (ValueError, TypeError):
                continue
            if incoming == today:
                kept.append(finding)
        elif meant == ["admin_roles"]:
            admin = incoming_payload.get("admin_roles", ("admin", "superuser"))
            if isinstance(admin, list) and sorted(admin) == sorted(stored_policy.admin_roles):
                kept.append(finding)
    return kept


FAIL_CLOSED_WIDENED_ALLOWS_ENV = "DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_NOT_APPLIED = "this rule is not applied"
_APPLIED_WIDELY = (
    "this rule applies more widely than written; set "
    f"{FAIL_CLOSED_WIDENED_ALLOWS_ENV} to stop applying it"
)


def fail_closed_widened_allows(env: Mapping[str, str] | None = None) -> bool:
    """Is DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS on? Off unless set to 1,
    true, yes or on. When on, a stored allow rule with a serious finding
    grants nothing (apply_fail_closed); deny rules are never touched."""
    source = os.environ if env is None else env
    return str(source.get(FAIL_CLOSED_WIDENED_ALLOWS_ENV, "") or "").strip().lower() in _TRUE_VALUES


def widened_allow_indexes(payload: Any, policy: PermissionPolicy | None = None) -> frozenset[int]:
    """The positions of the stored ALLOW rules that carry a serious finding:
    the rules the fail-closed setting stops applying. An allow is what the
    engine reads as one (the parsed rule's effect), so a deny is never in
    here. Raises what stored_policy_findings' parts raise; a caller deciding
    from it must fail closed on that (object_permission_store.load_policy)."""
    parsed = policy_from_dict(payload) if policy is None else policy
    found = set()
    for problem in policy_declaration_problems(payload):
        index = problem["index"]
        if index is None or parsed.rules[index].effect != "allow":
            continue
        if _explain_problem(problem, payload["rules"][index])[0]:
            found.add(index)
    return frozenset(found)


def apply_fail_closed(policy: PermissionPolicy, payload: Any) -> PermissionPolicy:
    """`policy` (policy_from_dict(payload)) with every stored allow rule that
    has a serious finding marked not_applied, so no decision is made from
    it. The rules stay in place and serialise as before: GET /permissions/
    policy still shows them and a save still has to fix them. Deny rules and
    rules without a serious finding are returned as they are; a policy with
    none is returned as the same object."""
    indexes = widened_allow_indexes(payload, policy)
    if not indexes:
        return policy
    return replace(policy, rules=tuple(
        replace(rule, not_applied=True) if index in indexes else rule
        for index, rule in enumerate(policy.rules)))


def stored_policy_findings(payload: Any, *, fail_closed: bool | None = None) -> list[dict[str, Any]]:
    """What the engine does today with each DRON mistake in a STORED policy.

    A serious finding on an ALLOW rule says which of two things holds
    (`fail_closed`, read from DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS when
    None): with the setting on the rule is not applied and `applied` is
    False; with it off the rule applies more widely than written. Nothing
    else here depends on the setting, and a deny is applied either way.

    Changes nothing itself: the file is read exactly as before
    (policy_from_dict). Each finding names the rule (index, package tag),
    the key, the check's message, `today` (what the engine does with it, in
    plain words), `fix`, and `serious` -- True when the mistake makes the
    policy allow MORE than written: a key that narrows an allow is ignored,
    a deny can never apply, or the rules list itself is ignored. Never
    carries a rule's `reason` text or a user id. Empty for a policy the
    engine refuses outright (the policy-invalid alert covers that).
    """
    try:
        policy = policy_from_dict(payload)
    except (ValueError, TypeError):
        return []
    if fail_closed is None:
        fail_closed = fail_closed_widened_allows()
    findings = []
    for problem in policy_declaration_problems(payload):
        rule = None
        if problem["index"] is not None:
            rule = payload["rules"][problem["index"]]
        serious, today, fix = _explain_problem(problem, rule)
        finding = {**problem, "serious": serious, "today": today, "fix": fix}
        if serious and rule is not None and policy.rules[problem["index"]].effect == "allow":
            if fail_closed:
                finding["today"] = (today.replace("so this allow applies", "so this allow would apply")
                                    + f"; {_NOT_APPLIED}")
            else:
                finding["today"] = f"{today}; {_APPLIED_WIDELY}"
            finding["applied"] = not fail_closed
        findings.append(finding)
    findings.sort(key=lambda finding: not finding["serious"])
    return findings


def finding_text(finding: Mapping[str, Any]) -> str:
    """One line for a log or an alert: where, which key, what happens, how
    to fix it. Built from the finding's own fields only."""
    key = f" key {finding['key']!r}" if finding.get("key") and finding.get("index") is not None else ""
    return f"{_where(finding)}{key}: {finding['today']}; {finding['fix']}"


# --- warnings: a policy that saves and works, but probably not as meant ----------
#
# "Record and warn, never decide": none of these refuses a save or changes a
# decision, and none is `serious` (that word stays "allows more than written":
# a spelling mistake the engine read loosely). They are findings of the same
# shape (index, package, key, message, today, fix, serious False) plus
# kind "warning", returned in the save answer and listed with the stored
# findings in GET /permissions/status. A rule a package shipped (it carries
# a `package` tag) is the package's own business and is never warned about.

_WRITE_ACTIONS = ("create", "update", "delete")
_BROAD_PRINCIPALS = {"registered": "every signed-in user", "public": "everyone, signed in or not"}
_WRITE_PHRASES = {"create": "add rows to", "update": "change every row of", "delete": "delete every row of"}
_ROW_FILTER_FIX = (
    'add a row_filter such as {"owner_id": "$user_id"} so each user reaches only their own rows, '
    "or give the rule to a role instead"
)


def _warning(index: int | None, rule: Any, key: str, message: str, today: str, fix: str) -> dict[str, Any]:
    package = rule.get("package") if isinstance(rule, Mapping) else None
    return {"index": index, "package": package if isinstance(package, str) else None, "key": key,
            "message": message, "today": today, "fix": fix, "serious": False, "kind": "warning"}


def _join_words(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


@dataclass(frozen=True)
class _PolicyUnderCheck:
    """A policy payload and what the box knows about it, as each warning
    check sees it. A context that is None was not available (or could not
    be read) and the check that needs it says nothing."""

    payload: Mapping[str, Any]
    rules: list  # the rules as written
    parsed: list  # PermissionRule | None, by index
    shipped: frozenset[int]  # indexes of rules a package shipped
    exempt: Collection[str]  # canonical_rule_keys never warned about
    collections: Collection[str] | None  # the collections that exist
    held_roles: Collection[str] | None  # roles identity users hold
    declared_fields: Mapping[str, Collection[str]] | None  # collection -> its schema's fields
    stored_fields: Mapping[str, Collection[str]] | None  # collection -> its records file's columns

    def ours(self) -> Iterator[tuple[int, PermissionRule]]:
        """The rules a check may warn about: readable, not shipped by a
        package, and not the starter policy's own."""
        for index, rule in enumerate(self.parsed):
            if rule is None or index in self.shipped:
                continue
            if canonical_rule_key(self.rules[index]) in self.exempt:
                continue
            yield index, rule

    def warn(self, index: int, key: str, message: str, today: str, fix: str) -> dict[str, Any]:
        return _warning(index, self.rules[index], key, message, today, fix)

    def fields_of(self, collection: str | None) -> set[str] | None:
        """The fields `collection` has: what its schema declares, `id`, and
        any column its records file already holds (records may carry fields
        the schema does not declare). None when its schema declares none or
        is not known: there is then no list to check a name against."""
        declared = (self.declared_fields or {}).get(collection) if collection else None
        if not declared:
            return None
        return set(declared) | {"id"} | set((self.stored_fields or {}).get(collection, ()))


def _warn_duplicate_rules(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for index, _rule in policy.ours():
        key = canonical_rule_key(policy.rules[index])
        if key in seen:
            out.append(policy.warn(
                index, "", f"rule {index} is the same as rule {seen[key]}",
                f"rule {index} is the same as rule {seen[key]}; it adds nothing and decides nothing",
                f"remove rule {index} and save the policy"))
        elif key is not None:
            seen[key] = index
    return out


def _warn_broad_writes(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        if (rule.effect == "allow" and rule.collection and not rule.object_id and not rule.row_filter
                and rule.principal in _BROAD_PRINCIPALS):
            wanted = [a for a in _WRITE_ACTIONS if a in rule.actions or "*" in rule.actions]
            if wanted:
                who = _BROAD_PRINCIPALS[rule.principal]
                what = _join_words([f"{_WRITE_PHRASES[a]} {rule.collection}" for a in wanted])
                out.append(policy.warn(
                    index, "",
                    f"{rule.principal} may {_join_words(wanted)} in {rule.collection} with no row_filter",
                    f"{who} can {what}; the rule has no row_filter",
                    _ROW_FILTER_FIX))
    return out


def _warn_user_object_rules(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        user_object = parse_user_object_id(rule.object_id) if rule.object_id else None
        if rule.effect == "allow" and user_object is not None \
                and rule.principal != f"user:{user_object[0]}":
            # The rule an operator writes to share a user object, and which
            # no route honours (docs/user-object-sharing.md): it saved
            # cleanly and nothing happened, with nothing to say why.
            out.append(policy.warn(
                index, "object_id",
                f"object_id {rule.object_id!r} is a user object; a policy rule does not share one",
                f"{rule.object_id!r} still answers everyone but user {user_object[0]} and the operator "
                "404 on every route; this rule opens it to nobody",
                f"share it by user id instead (its owner or the operator): "
                f"PUT /objects/{rule.object_id}?shares=true -- docs/user-object-sharing.md"))
    return out


def _warn_filtered_owner_allows(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    """A row-filtered `owner` allow under legacy (_owner_rule_waits_for_row,
    security review of A5, MED-1): the owner fallback grants every row of
    the owner's the filter leaves out, and the record API's collection-level
    question does not take the rule, so as written it narrows nothing and
    opens no list. It takes effect under dron-1."""
    if (policy.payload.get("combining") or COMBINING_LEGACY) != COMBINING_LEGACY:
        return []
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        if rule.effect == "allow" and rule.principal == "owner" and rule.row_filter:
            out.append(policy.warn(
                index, "row_filter",
                "a row-filtered owner rule only takes effect under \"combining\": \"dron-1\"",
                "under legacy the owner fallback still grants the owner's rows this filter leaves out "
                "(read, update, delete), and the record API's lists and pre-lookup writes do not take "
                "this rule, so it narrows nothing",
                "switch the policy to \"combining\": \"dron-1\" (no owner fallback; the filter then "
                "decides), or keep legacy and write it for registered with the owner key in the filter "
                "({\"owner_id\": \"$user_id\", ...}) plus an owner_fallback deny for the actions it "
                "narrows (docs/permissions-model.md)"))
    return out


def _warn_missing_collections(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    if policy.collections is None:
        return []
    shipped_collections = {policy.parsed[i].collection for i in policy.shipped if policy.parsed[i].collection}
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        if rule.collection and rule.collection not in policy.collections \
                and rule.collection not in shipped_collections:
            close = difflib.get_close_matches(rule.collection, sorted(policy.collections), n=1, cutoff=0.6)
            fix = ("check the spelling" + (f"; did you mean {close[0]!r}?" if close else "")
                   + " -- a collection created later is matched once it exists")
            protects = "grants nothing yet" if rule.effect == "allow" else "protects nothing"
            out.append(policy.warn(
                index, "collection",
                f"collection {rule.collection!r} does not exist (no schema, no records, no object)",
                f"no collection named {rule.collection!r} exists yet, so this {rule.effect} {protects}", fix))
    return out


def _warn_row_filter_fields(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    """A row_filter that tests a field the collection does not have.

    Found by a simulation: `{"customer_idd": "$user_id"}` saved without a
    word and every customer's list went empty. No row has the field, so
    every row is tested as if it were blank there. Only for a collection
    whose schema declares fields (a collection with none has no list to
    check against); a column the records file already holds counts as a
    field, because records may carry fields the schema does not declare."""
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        known = policy.fields_of(rule.collection)
        if known is None or not rule.row_filter:
            continue
        for name in rule.row_filter:
            if name in known:
                continue
            close = difflib.get_close_matches(str(name), sorted(known), n=1, cutoff=0.6)
            effect = ("so this allow matches no row a user could own" if rule.effect == "allow"
                      else "so this require refuses every row it applies to" if rule.effect == "require"
                      else "so this deny matches no row it was meant for and protects nothing")
            out.append(policy.warn(
                index, "row_filter",
                f"row_filter field {name!r} is not a field of {rule.collection}",
                f"no row of {rule.collection} has a field named {name!r}; every row is tested as if "
                f"it were blank there, {effect}",
                "check the spelling" + (f"; did you mean {close[0]!r}?" if close else "")
                + f", or add the field to the {rule.collection} schema"))
    return out


_OWNERSHIP_VARIABLES = ("$user_id", "$account_id")
_FILTERED_ACTIONS = ("read", "update", "delete")


def _ownership_filters(rule: PermissionRule) -> dict[str, Any]:
    """The row_filter entries of `rule` that say "the caller's own": a field
    tested for equality with $user_id or $account_id."""
    found: dict[str, Any] = {}
    for name, expected in rule.row_filter.items():
        for condition in _iter_conditions(expected):
            op, value = _condition_op_value(condition)
            if op == "eq" and isinstance(value, str) and value in _OWNERSHIP_VARIABLES:
                found[str(name)] = value
    return found


def _warn_create_outside_row_filter(policy: _PolicyUnderCheck) -> list[dict[str, Any]]:
    """Rules that do not fit together: rows are shown to (or changed by)
    whoever a field names, and a create rule lets the same people write
    that field freely.

    Found by a simulation, and reproduced: `registered` read and update
    with `{"customer_id": "$user_id"}`, and `registered` create with no
    row_filter. Any signed-in user then created an order naming another
    customer's id, and it appeared in that customer's list. Each rule is
    reasonable alone; a row filter on the create rule refuses it (403).

    Warned for an allow of create whose principal is the filtered rule's
    own, or everyone (`registered`, `public`). A create given to another
    role is left alone: staff entering rows for customers is the usual
    reason, as is an `on_behalf` rule. `owner_id` on a collection that
    declares it is left alone too: the server fills it in and refuses a
    create naming somebody else (docs/permissions-model.md, "Who owns a
    record you create"); when the schema is not known, `owner_id` is given
    the benefit of the doubt. A filter on a field the collection does not
    have is the row_filter field check's to report, not this one's."""
    filtered: dict[str, list[tuple[int, PermissionRule, str, str]]] = {}
    for index, rule in enumerate(policy.parsed):
        if rule is None or rule.effect != "allow" or not rule.collection or rule.object_id:
            continue
        if not any(action in rule.actions for action in _FILTERED_ACTIONS) and "*" not in rule.actions:
            continue
        known = policy.fields_of(rule.collection)
        for name, variable in _ownership_filters(rule).items():
            if known is None or name in known:
                filtered.setdefault(rule.collection, []).append((index, rule, name, variable))
    out: list[dict[str, Any]] = []
    for index, rule in policy.ours():
        if rule.effect != "allow" or rule.object_id or rule.on_behalf \
                or not ("create" in rule.actions or "*" in rule.actions):
            continue
        told: set[str] = set()
        for other_index, other, name, variable in filtered.get(rule.collection or "", ()):
            if name in rule.row_filter or name in told:
                continue
            if rule.principal != other.principal and rule.principal not in _BROAD_PRINCIPALS:
                continue
            if name == "owner_id":
                declared = (policy.declared_fields or {}).get(rule.collection)
                if policy.declared_fields is None or (declared and "owner_id" in declared):
                    continue
            told.add(name)
            who = _BROAD_PRINCIPALS.get(rule.principal, f"anyone who is {rule.principal}")
            acts = _join_words([a for a in _FILTERED_ACTIONS if a in other.actions or "*" in other.actions])
            row_filter = json.dumps({**rule.row_filter, name: variable})
            out.append(policy.warn(
                index, "row_filter",
                f"rule {index} lets {rule.principal} create rows in {rule.collection} with any {name}, "
                f"but rule {other_index} limits {acts} to rows whose {name} is the caller's own",
                f"{who} can create a row in {rule.collection} that names another user in {name}; "
                f"it then appears among that user's rows, because rule {other_index} decides whose "
                f"row it is by {name} and rule {index} does not check {name} on create",
                f'add "row_filter": {row_filter} to rule {index}, so a create is refused unless '
                f"{name} is the caller's own ({variable})"))
    return out


# One function per rule-level warning: (policy) -> warnings. To warn about
# something new, write the function and add it here; the save answer,
# GET /permissions/status and the startup log all read this list through
# policy_warnings. Order is the order within one rule's warnings.
_POLICY_RULE_CHECKS = (
    _warn_duplicate_rules,
    _warn_broad_writes,
    _warn_user_object_rules,
    _warn_filtered_owner_allows,
    _warn_missing_collections,
    _warn_row_filter_fields,
    _warn_create_outside_row_filter,
)


def policy_warnings(
    payload: Any,
    *,
    collections: Collection[str] | None = None,
    held_roles: Collection[str] | None = None,
    exempt: Collection[str] = (),
    declared_fields: Mapping[str, Collection[str]] | None = None,
    stored_fields: Mapping[str, Collection[str]] | None = None,
) -> list[dict[str, Any]]:
    """The warnings for a policy payload; changes and refuses nothing.

    `collections` are the names that exist (object_collections.existing_
    collection_names, plus any the caller trusts); None skips the missing
    collection check. `held_roles` are the roles users hold (identity users);
    None skips the role check. `exempt` holds canonical_rule_keys of rules
    never warned about (the starter policy's). `declared_fields` maps a
    collection to the fields its schema declares and `stored_fields` to the
    columns its records file holds; None skips the row_filter field check.
    A payload the engine cannot read gives none: the save check and the
    invalid-policy alert already speak for it.

    Each check is one function in _POLICY_RULE_CHECKS, and each sees the
    whole policy, so a check may compare rules with each other.
    """
    if not isinstance(payload, Mapping) or not isinstance(payload.get("rules", []), list):
        return []
    try:
        policy_from_dict(payload)
    except (ValueError, TypeError):
        return []
    rules = payload.get("rules", [])
    parsed: list[PermissionRule | None] = []
    for rule in rules:
        try:
            parsed.append(rule_from_dict(rule))
        except (ValueError, TypeError):
            parsed.append(None)
    shipped = frozenset(i for i, rule in enumerate(parsed) if rule is not None and rule.package)
    under_check = _PolicyUnderCheck(
        payload=payload, rules=rules, parsed=parsed, shipped=shipped, exempt=exempt,
        collections=collections, held_roles=held_roles,
        declared_fields=declared_fields, stored_fields=stored_fields)
    warnings: list[dict[str, Any]] = []
    for check in _POLICY_RULE_CHECKS:
        warnings.extend(check(under_check))
    warnings.sort(key=lambda warning: warning["index"])  # stable: a rule's warnings stay in check order

    if held_roles is not None:
        warnings.extend(_role_warnings(payload, parsed, rules, set(shipped), held_roles))
    return warnings


def _role_warnings(payload: Mapping[str, Any], parsed: list, rules: list, shipped: set[int],
                   held_roles: Collection[str]) -> list[dict[str, Any]]:
    declared = payload.get("roles")
    declared_names = {name for name in declared if isinstance(name, str)} if isinstance(declared, Mapping) else set()
    admin = payload.get("admin_roles", ("admin", "superuser"))
    declared_names |= {name for name in admin if isinstance(name, str)} if isinstance(admin, (list, tuple)) else set()
    user_roles = payload.get("user_roles")
    assigned: set[str] = set()
    if isinstance(user_roles, Mapping):
        for held in user_roles.values():
            if isinstance(held, list):
                assigned |= {name for name in held if isinstance(name, str)}
    named_in_rules: dict[str, int] = {}
    for index, rule in enumerate(parsed):
        if rule is not None and rule.principal.startswith("role:"):
            named_in_rules.setdefault(rule.principal.removeprefix("role:"), index)
    out: list[dict[str, Any]] = []
    known = set(held_roles) | declared_names | assigned | set(named_in_rules)

    def hint(name: str, pool: Collection[str]) -> str:
        close = difflib.get_close_matches(name, sorted(pool - {name}), n=1, cutoff=0.6)
        return f"; did you mean {close[0]!r}?" if close else ""

    for name, index in sorted(named_in_rules.items(), key=lambda item: item[1]):
        if index in shipped or name in held_roles or name in declared_names or name in assigned:
            continue
        out.append(_warning(
            index, rules[index], "principal",
            f"role {name!r} is held by no user and named nowhere else",
            f"no user holds the role {name!r}, so this rule matches nobody today",
            f"check the spelling{hint(name, known)}, or give the role to a user"))
    if isinstance(user_roles, Mapping):
        warned: set[str] = set()
        for held in user_roles.values():
            for name in held if isinstance(held, list) else []:
                if (not isinstance(name, str) or name in warned or name in held_roles
                        or name in declared_names or name in named_in_rules):
                    continue
                warned.add(name)
                out.append(_warning(
                    None, None, "user_roles",
                    f"role {name!r} is given to a user but no rule and no other user mentions it",
                    f"the role {name!r} grants nothing: no rule names role:{name} and no user holds it otherwise",
                    f"check the spelling{hint(name, known)}, or add a rule for role:{name}"))
    return out


def _explain_problem(problem: Mapping[str, Any], rule: Any) -> tuple[bool, str, str]:
    """(serious, today, fix) for one problem of a policy the engine reads."""
    key = problem["key"]
    message = problem["message"]
    if rule is None:
        return _explain_policy_key(key, message)
    effect = str(rule.get("effect", "")).lower()
    deny = effect == "deny"
    value = rule.get(key)
    if effect == "require":
        return _explain_require_problem(key, message)
    if key not in RULE_KEYS:
        match = difflib.get_close_matches(key, sorted(RULE_KEYS), n=1, cutoff=0.6)
        closest = match[0] if match else None
        fix = (f"rename it to {closest!r}" if closest else f"remove {key!r}") + " and save the policy"
        if closest in _NARROWING_RULE_KEYS and not deny:
            return (True, f"the engine ignores this key, so this allow applies "
                          f"{_NARROWING_RULE_KEYS[closest]}", fix)
        if closest in _NARROWING_RULE_KEYS:
            return (False, "the engine ignores this key, so this deny applies more widely than written", fix)
        return (False, "the engine ignores this key", fix)
    if value is None and key in _NARROWING_RULE_KEYS:
        fix = f"remove {key!r}, or give it a value, and save the policy"
        if deny:
            return (False, f"the engine reads null as no {key}, so this deny applies more widely than written", fix)
        return (True, f"the engine reads null as no {key}, so this allow applies "
                      f"{_NARROWING_RULE_KEYS[key]}", fix)
    if key == "effect":
        return (False, f"read as {effect!r}", f"write it as {effect!r}")
    if key == "principal":
        fix = ("write the principal as public, registered, owner, role:<name>, user:<id>, "
               "account:<id> or subscription:<plan>")
        if deny:
            return (True, "this principal matches nobody, so this deny never applies", fix)
        return (False, "this principal matches nobody, so this allow grants nothing", fix)
    if key in ("valid_from", "expires_at"):
        fix = f"write {key} as an ISO-8601 date or timestamp, such as 2027-01-31T00:00:00Z"
        if deny:
            return (True, f"the engine cannot read this {key}, so this deny never applies", fix)
        return (False, f"the engine cannot read this {key}, so this allow never applies", fix)
    if key == "actions":
        actions = value if isinstance(value, list) else []
        real = [action for action in actions if isinstance(action, str) and action in RULE_ACTIONS]
        fix = "list each action once, from: " + ", ".join(sorted(RULE_ACTIONS))
        if deny and not real:
            return (True, "this deny names no real action, so it never applies", fix)
        if len(real) != len(actions):
            return (False, "an action that is not one matches no request", fix)
        return (False, "an action listed twice is read once", fix)
    if key == "row_filter":
        return _explain_row_filter(message, deny)
    if key in ("collection", "object_id"):
        return (False, f"read as the text {str(value)!r}, matched exactly as written",
                f"write {key} as a name made of {_NAMES_ARE}")
    if key in ("fields", "denied_fields"):
        return (False, "each entry is read as text, matched exactly as written",
                f"write {key} as a list of field names made of {_NAMES_ARE}")
    if key in ("reason", "package"):
        return (False, "read as text", f"write {key} as text")
    return (False, "the engine reads this more loosely than DRON", "correct it as the message says")


def _explain_require_problem(key: str, message: str) -> tuple[bool, str, str]:
    """(serious, today, fix) for a stored require rule. Serious is a mistake
    that, read loosely, would make the require refuse LESS than written --
    apply to nobody, never, or to no row. The engine does not read those
    loosely: it marks the rule broken and reads the key the strict way
    (_mark_broken_requires), so `today` says what it does instead, which is
    refuse more. A mistake that already makes it refuse more (a dropped
    collection: every collection) is not serious."""
    if key not in RULE_KEYS:
        match = difflib.get_close_matches(key, sorted(RULE_KEYS), n=1, cutoff=0.6)
        closest = match[0] if match else None
        fix = (f"rename it to {closest!r}" if closest else f"remove {key!r}") + " and save the policy"
        if closest == "row_filter":
            return (True, "the engine cannot read this key as a row filter, so no row meets this "
                          "require and it refuses every row it applies to", fix)
        return (False, "the engine ignores this key, so this require applies more widely than written", fix)
    if key == "row_filter":
        fix = ('give the require a row_filter naming what every row must match, such as '
               '{"account_id": "$account_id"} (docs/permissions-model.md)')
        if message == _REQUIRE_NEEDS_FILTER:
            return (True, "this require has no row filter, so no row meets it and it refuses every "
                          "row it applies to", fix)
        return (False, "as the engine reads it this filter matches no row, so this require refuses "
                       "every row it applies to", fix)
    if key == "object_id":
        return (True, "this require names an object, which has no rows; the engine ignores object_id "
                      "and fences every row of the rule's collection",
                "remove object_id and name the collection whose rows it fences")
    if key == "principal":
        return (True, "this principal matches nobody as written, so the engine applies this require "
                      "to everybody but an admin",
                "write the principal as public, registered, owner, role:<name>, user:<id>, "
                "account:<id> or subscription:<plan>")
    if key in ("valid_from", "expires_at"):
        return (True, f"the engine cannot read this {key}, so it holds this require in force at all times",
                f"write {key} as an ISO-8601 date or timestamp, such as 2027-01-31T00:00:00Z")
    if key == "actions":
        return (True, "an action that is not one cannot be matched, so the engine applies this require "
                      "to every action",
                "list each action once, from: " + ", ".join(sorted(RULE_ACTIONS)))
    if key in ("fields", "denied_fields"):
        return (False, f"the engine ignores {key} on a require and judges the whole row",
                f"remove {key} and save the policy")
    if key == "collection" and message == _REQUIRE_NEEDS_COLLECTION:
        return (False, "without a collection this require applies to every collection",
                "name the collection whose rows it fences")
    if key == "collection":
        return (False, "read as the text given, matched exactly as written",
                f"write collection as a name made of {_NAMES_ARE}")
    if key in ("reason", "package"):
        return (False, "read as text", f"write {key} as text")
    return (False, "the engine reads this more loosely than DRON", "correct it as the message says")


def _explain_row_filter(message: str, deny: bool) -> tuple[bool, str, str]:
    fix = ('write the filter as field: value, a $-variable such as "$user_id", or '
           '{"op": ..., "value": ...} (docs/permissions-model.md)')
    if ": unknown key " in message:
        return (False, "the engine ignores the extra key in the condition", fix)
    if " is not one of " in message:
        op = message.split("op ", 1)[1].split(" is not", 1)[0].strip("'\"")
        if op.strip().lower() in FILTER_OPERATORS:
            return (False, f"read as op {op.strip().lower()!r}", f"write the op as {op.strip().lower()!r}")
        return (False, "the engine does not know this op, so a request that reaches this rule "
                       "fails with an error instead of a decision", fix)
    if deny:
        return (True, "as the engine reads it this filter matches no row, so this deny never applies", fix)
    return (False, "as the engine reads it this filter matches no row, so this allow grants nothing", fix)


def _explain_policy_key(key: str, message: str) -> tuple[bool, str, str]:
    if key in POLICY_KEYS:
        if key == "access_mode":
            return (False, "read as role_based", 'write "access_mode": "role_based"')
        if key in ("user_roles", "admin_roles"):
            return (False, "each role is read as text, and a role listed twice is read once",
                    f"write {key} with each role name once, as text")
        return (False, "the engine reads this more loosely than DRON", "correct it as the message says")
    match = difflib.get_close_matches(key, sorted(POLICY_KEYS), n=1, cutoff=0.6)
    closest = match[0] if match else None
    fix = (f"rename it to {closest!r}" if closest else f"remove {key!r}") + " and save the policy"
    if closest == "rules":
        return (True, "the engine ignores this key, so none of the rules under it apply, "
                      "their denies included", fix)
    if closest == "admin_roles":
        return (True, "the engine ignores this key, so the default admin roles (admin, superuser) "
                      "bypass every rule", fix)
    return (False, "the engine ignores this key", fix)


ON_BEHALF_PRINCIPAL_PREFIXES = ("role:", "user:")


def _check_on_behalf_rule(rule: "PermissionRule") -> None:
    """Refuse an `on_behalf` rule that would grant more than staff entry.

    On-behalf creation hands somebody else a row: the owner fallback then
    lets that person read, update and delete it, and every owner-scoped rule
    counts it as theirs. So the grant is held to the narrowest shape that
    still serves "a treasurer records a donation for a donor": an allow, on
    one named collection, covering create, for a role or one named user.
    `registered`, `public`, `account:` and `subscription:` are refused because
    each is a population, not staff -- "any signed-in user may create rows
    owned by anyone" is exactly the forgery the create path refuses. A rule
    outside this shape is an invalid policy (fail closed), not a rule that
    quietly grants nothing.
    """
    if rule.on_behalf is not True:
        raise ValueError("Permission rule on_behalf must be true or false")
    if rule.effect != "allow":
        raise ValueError("Permission rule on_behalf is only valid on an allow rule")
    if "create" not in rule.actions and "*" not in rule.actions:
        raise ValueError("Permission rule on_behalf needs create among its actions")
    if not rule.collection:
        raise ValueError("Permission rule on_behalf must name a collection")
    if not rule.principal.startswith(ON_BEHALF_PRINCIPAL_PREFIXES):
        raise ValueError(
            "Permission rule on_behalf is only valid for a role:<name> or user:<id> "
            f"principal, not {rule.principal!r}: on-behalf creation is a staff grant"
        )


def check_create_on_behalf(
    subject: PermissionSubject | None,
    *,
    policy: PermissionPolicy | None,
    collection: str,
    record: Mapping[str, Any],
    now: datetime | None = None,
) -> PermissionDecision:
    """May this subject create `record`, whose owner_id names somebody else?

    Asked by the record API after the ordinary create check has passed and
    only when owner_id is not the caller. Allowed for an admin role, or when
    an active allow rule with `on_behalf: true` covers create on this
    collection for this subject and its row filter matches the record as
    sent; an explicit deny that matches, or a require the record does not
    meet, still refuses. Anything else is a
    refusal: without a policy there is nobody to grant it (fail closed).
    """
    actor = subject or PermissionSubject.anonymous()
    if policy is None:
        return PermissionDecision.deny("no permission policy grants on-behalf creation")
    dron_1 = decides_dron_1(policy)  # first: a mode it cannot decide raises, even for an admin
    roles = _subject_roles(actor, policy)
    if _has_admin_role(roles, policy):
        return PermissionDecision.allow("admin role")
    checked_at = now or datetime.now(timezone.utc)
    explicit_deny = _matching_rule(
        policy.rules, actor, roles, CREATE,
        collection=collection, object_id=None, record=record, effect="deny", now=checked_at,
    )
    if explicit_deny is not None:
        return PermissionDecision.deny(explicit_deny.reason or "explicit deny")
    unmet = _failing_require(
        _require_rules(policy.rules), actor, roles, CREATE,
        collection=collection, object_id=None, record=record, now=checked_at,
    )
    if unmet is not None:
        return PermissionDecision.deny(unmet.reason or _REQUIRE_UNMET)
    on_behalf_rules = (rule for rule in policy.rules if rule.on_behalf)
    grant = _matching_rule(
        on_behalf_rules, actor, roles, CREATE,
        collection=collection, object_id=None, record=record, effect="allow", now=checked_at,
    )
    if grant is None:
        return PermissionDecision.deny("no rule lets you create a record owned by someone else")
    if dron_1:
        # Only an on_behalf grant lets this create happen, so (A3) its keys
        # are bounded by the union of those grants' lists; the record API
        # holds the write to this decision AND the ordinary create one.
        # Under legacy the decision carries no lists, as before.
        fields, denied_fields = _combined_field_lists(_granting_allows(
            grant, on_behalf_rules, actor, roles, CREATE,
            collection=collection, object_id=None, record=record, now=checked_at))
        return PermissionDecision.allow(grant.reason or f"{grant.principal} on_behalf rule",
                                        fields=fields, denied_fields=denied_fields)
    return PermissionDecision.allow(grant.reason or f"{grant.principal} on_behalf rule")


def policy_from_dict(payload: Mapping[str, Any]) -> PermissionPolicy:
    """Build a policy from JSON-compatible data."""
    if not isinstance(payload, Mapping):
        raise ValueError("Permission policy must be an object")

    access_mode = _optional_string(payload.get("access_mode")) or "role_based"
    if access_mode not in ACCESS_MODES:
        raise ValueError(f"Permission access_mode must be one of: {', '.join(sorted(ACCESS_MODES))}")

    roles_payload = payload.get("roles", {})
    if not isinstance(roles_payload, Mapping):
        raise ValueError("Permission policy roles must be an object")
    roles: dict[str, dict[str, Any]] = {}
    for role, metadata in roles_payload.items():
        role_name = _string_value(role)
        if not role_name:
            raise ValueError("Permission role names must be strings")
        if not isinstance(metadata, Mapping):
            raise ValueError(f"Permission role metadata must be an object: {role_name}")
        roles[role_name] = dict(metadata)

    user_roles_payload = payload.get("user_roles", {})
    if not isinstance(user_roles_payload, Mapping):
        raise ValueError("Permission policy user_roles must be an object")
    user_roles: dict[str, tuple[str, ...]] = {}
    for user_id, role_names in user_roles_payload.items():
        normalized_user_id = _string_value(user_id)
        if not normalized_user_id:
            raise ValueError("Permission user_roles keys must be strings")
        user_roles[normalized_user_id] = _string_tuple(
            role_names,
            f"user_roles.{normalized_user_id}",
        )

    rules_payload = payload.get("rules", ())
    if not isinstance(rules_payload, (list, tuple)):
        raise ValueError("Permission policy rules must be a list")
    rules = _mark_broken_requires(tuple(rule_from_dict(rule) for rule in rules_payload), rules_payload)

    combining = payload.get("combining")
    if combining is not None and combining not in COMBINING_AVAILABLE:
        # Not read loosely, unlike most of a stored file: a mode the engine
        # does not decide cannot be decided as another one (see
        # COMBINING_LEGACY). Raising makes the policy invalid: callers fail
        # closed (503), as for an unknown access_mode.
        raise ValueError(f"Permission combining must be one of: {', '.join(COMBINING_MODES)}")

    return PermissionPolicy(
        access_mode=access_mode,
        roles=roles,
        user_roles=user_roles,
        rules=rules,
        admin_roles=_string_tuple(payload.get("admin_roles", ("admin", "superuser")), "admin_roles"),
        combining=combining,
    )


def rule_to_dict(rule: PermissionRule) -> dict[str, Any]:
    """Return a JSON-compatible rule."""
    payload: dict[str, Any] = {
        "effect": rule.effect,
        "actions": sorted(rule.actions),
        "principal": rule.principal,
        "row_filter": dict(rule.row_filter),
        "denied_fields": sorted(rule.denied_fields),
        "reason": rule.reason,
    }

    if rule.collection is not None:
        payload["collection"] = rule.collection
    if rule.object_id is not None:
        payload["object_id"] = rule.object_id
    if rule.fields is not None:
        payload["fields"] = sorted(rule.fields)
    if rule.valid_from is not None:
        payload["valid_from"] = rule.valid_from
    if rule.expires_at is not None:
        payload["expires_at"] = rule.expires_at
    if rule.package is not None:
        payload["package"] = rule.package
    if rule.on_behalf:
        # Only when set, so every rule written before the key existed keeps
        # its exact dict -- and so its merge key (object_packages).
        payload["on_behalf"] = True

    return payload


WIDE_PRINCIPALS = ("registered", "public")


def wide_rule_reason(rule: PermissionRule) -> str | None:
    """One line saying why an allow rule is "wide", or None when it is not.

    Wide: an allow for everyone signed in (`registered`) or everyone at all
    (`public`) that names neither a collection nor an object. A rule that
    names no resource matches every resource (`_resource_matches`), so it
    grants its actions on every object and every collection at once, and the
    engine returns the first allow rule that matches without comparing it
    with the narrower ones: a package's row filter or object grant after it
    decides nothing it already covered. The starter policy used to ship one
    ("signed-in users can read and run objects"); a box that started from it
    still has it, and nothing removes it (it carries no `package` tag).
    """
    if rule.effect != "allow" or rule.principal not in WIDE_PRINCIPALS:
        return None
    if rule.collection or rule.object_id:
        return None
    who = "every signed-in user" if rule.principal == "registered" else "everyone, signed in or not"
    actions = ", ".join(sorted(rule.actions)) or "nothing"
    return (f"gives {who} {actions} on EVERY object and collection, whatever the packages "
            f"grant or filter; remove it or give it a collection or object_id")


def policy_to_dict(policy: PermissionPolicy) -> dict[str, Any]:
    """Return a JSON-compatible policy.

    ``combining`` is written only when the policy holds the key, so a file
    that never had it is saved byte for byte as before."""
    payload: dict[str, Any] = {
        "access_mode": policy.access_mode,
        "roles": {role: dict(metadata) for role, metadata in sorted(policy.roles.items())},
        "user_roles": {
            user_id: list(role_names)
            for user_id, role_names in sorted(policy.user_roles.items())
        },
        "rules": [rule_to_dict(rule) for rule in policy.rules],
        "admin_roles": list(policy.admin_roles),
    }
    if policy.combining is not None:
        payload["combining"] = policy.combining
    return payload


def decision_to_dict(decision: PermissionDecision) -> dict[str, Any]:
    """Return a JSON-compatible permission decision."""
    return {
        "allowed": decision.allowed,
        "reason": decision.reason,
        "code": decision.code,
        "http_status": decision.http_status,
        "row_filter": dict(decision.row_filter),
        "fields": sorted(decision.fields) if decision.fields is not None else None,
        "denied_fields": sorted(decision.denied_fields),
    }


def subject_roles(subject: PermissionSubject, policy: PermissionPolicy) -> frozenset[str]:
    """Return roles assigned directly and through the active policy."""
    return _subject_roles(subject, policy)


def subject_has_admin_role(subject: PermissionSubject, policy: PermissionPolicy) -> bool:
    """Return True when the subject has one of the policy admin roles."""
    return _has_admin_role(_subject_roles(subject, policy), policy)


def subject_reads_every_row(
    subject: PermissionSubject | None,
    collection: str,
    *,
    policy: PermissionPolicy | None,
    now: datetime | None = None,
) -> bool:
    """True only when ``subject`` may read EVERY row ``collection`` holds or
    could hold, whole -- the test for being shown a number computed over all
    of them (object_attention: a code provider's count is folded with no
    viewer, so it may only reach someone the rows themselves could reach).

    Fail closed: anything this cannot prove is False. Concretely, in the
    engine's own order: yes for an admin role; no when any deny or require
    that applies to the subject could refuse a row (unfiltered, filtered, or
    for the `owner` principal -- the collection-level question skips the
    last two, see _matching_rule, so they are looked for here); yes when the access
    mode allows the read with no rule; yes when some active allow rule that
    applies grants the read with no row filter and no field restriction --
    ANY such rule, not the first matching one, since a manager usually also
    matches the `registered` own-rows rule listed before theirs; else no
    (owner-fallback reads are per row by definition).
    """
    if policy is None:
        return False
    dron_1 = decides_dron_1(policy)  # first: a mode it cannot decide raises, even for an admin
    actor = subject or PermissionSubject.anonymous()
    roles = _subject_roles(actor, policy)
    if _has_admin_role(roles, policy):
        return True
    checked_at = _normalize_datetime(now or datetime.now(timezone.utc))

    def applies(rule: PermissionRule) -> bool:
        return (_rule_is_active(rule, checked_at) and _action_matches(rule, READ)
                and _resource_matches(rule, collection=collection, object_id=None))

    for rule in policy.rules:
        # A require that applies to the subject may refuse a row as surely
        # as a filtered deny: whatever its filter, some row can fail it (a
        # blank field always does), so a number over all rows is not theirs.
        # Its reach is the engine's own (_require_miss), broken keys read
        # strictly: a require the engine applies here is never skipped.
        if rule.effect == "require":
            if _require_miss(rule, actor, roles, READ, collection=collection, object_id=None,
                             record=None, now=checked_at, owner_reaches=True) is None:
                return False
            continue
        if rule.effect == "deny" and applies(rule) and (
                rule.principal == "owner"
                or _principal_matches(rule.principal, actor, roles, record=None)):
            return False
    if _access_mode_decision(actor, policy.access_mode, READ,
                             collection=collection, object_id=None).allowed:
        return True
    if dron_1 and any(
            rule.effect == "allow" and not rule.not_applied and applies(rule) and rule.denied_fields
            and (rule.principal == "owner"
                 or _principal_matches(rule.principal, actor, roles, record=None))
            for rule in policy.rules):
        # dron-1 (A3): a deny-list on ANY allow that grants a read vetoes the
        # field on the rows it grants, even beside a rule granting the row
        # whole, so no rule here proves "every row, whole". Fail closed.
        return False
    return any(
        rule.effect == "allow" and not rule.not_applied and applies(rule) and not rule.row_filter
        and rule.fields is None and not rule.denied_fields
        and rule.principal != "owner"
        and _principal_matches(rule.principal, actor, roles, record=None)
        for rule in policy.rules)


def record_matches_filter(
    record: Mapping[str, Any],
    row_filter: Mapping[str, Any],
    subject: PermissionSubject,
) -> bool:
    """Return True when a record's stored values satisfy a filter/guard.

    Shared by row filters, schema transition guards, and 58's query/filter
    layer -- the one flat-condition evaluator in the codebase. Each key's
    value is one of:

    - a literal string, or a $-variable (see ``_resolve_filter_value``):
      the pre-existing row-filter/transition-guard shape, an implicit
      ``eq``. An empty stored field never matches a $-variable, and a
      field the record does not have at all (or holds as None) never
      matches ``eq`` against anything -- not a $-variable that resolved to
      nothing, not a literal null (see ``_condition_matches``).
    - a single condition, ``{"op": <FILTER_OPERATORS>, "value": ...}``
      (see ``filter_condition``).
    - a list of such conditions, ANDed -- lets one field carry more than
      one clause (a date range: ``created_at.gte=X&created_at.lte=Y``).

    ``in``'s value (and a $-variable that resolves to a tuple, e.g.
    ``$accessible_projects``) is treated as a membership set. ``gte``/
    ``lte``/``gt``/``lt`` compare numerically when both sides parse as a
    number, then as ISO dates/datetimes read in UTC (no offset is UTC, a
    date alone is UTC midnight), else as text when the bound is plain text.
    Against a number or date bound, a missing, blank or other value cannot
    be compared and does not match here; a deny rule reads that the other
    way (see ``_record_matches_filter``). Callers that need a
    guaranteed-correct ordered compare (58's HTTP/MCP surfaces) type-validate the value against the field's
    schema type before it ever reaches this matcher.
    """
    return _record_matches_filter(record, row_filter, subject)


def filter_condition(op: str, value: Any) -> dict[str, Any]:
    """Build one ``{"op": op, "value": value}`` condition for a row_filter/
    query-filter value passed to ``record_matches_filter``."""
    return {"op": op, "value": value}


def principal_matches(
    principal: str,
    subject: PermissionSubject,
    policy: PermissionPolicy,
    *,
    record: Mapping[str, Any] | None = None,
) -> bool:
    """Return True when a portable principal matches the subject."""
    return _principal_matches(
        principal,
        subject,
        _subject_roles(subject, policy),
        record=record,
    )


def _no_role_rule_reason(action: str, collection: str | None, object_id: str | None) -> str:
    """The reason for a role-based fall-through deny. It says which action
    and resource were checked, so a typo'd collection or a missing grant is
    visible -- and only what the caller asked about: never a rule, a role,
    a record or another user's data."""
    if object_id:
        return f"no matching role rule for {action} on object {object_id}"
    if collection:
        return f"no matching role rule for {action} on collection {collection}"
    return f"no matching role rule for {action}"


def _access_mode_decision(
    subject: PermissionSubject,
    access_mode: str,
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
) -> PermissionDecision:
    mode = access_mode.lower()

    if mode == "public":
        if action in PUBLIC_READ_ACTIONS:
            return PermissionDecision.allow("public access")
        return PermissionDecision.deny("public access is read-only")

    if mode == "registered":
        if subject.is_authenticated and action in PUBLIC_READ_ACTIONS:
            return PermissionDecision.allow("registered access")
        return PermissionDecision.deny(
            "registered user required",
            code="authentication_required",
            http_status=401,
        )

    if mode == "subscription":
        if subject.subscriptions and action in PUBLIC_READ_ACTIONS:
            return PermissionDecision.allow("subscription access")
        if subject.subscriptions:
            return PermissionDecision.deny("subscription access is read-only")
        return PermissionDecision.deny(
            "subscription required",
            code="payment_required",
            http_status=402,
        )

    if mode == "password":
        return PermissionDecision.deny(
            "password gate must authenticate before policy check",
            code="authentication_required",
            http_status=401,
        )

    if mode == "role_based":
        return PermissionDecision.deny(_no_role_rule_reason(action, collection, object_id))

    if mode == "private":
        return _owner_fallback(
            subject,
            action,
            object_id=object_id,
            record=None,
            allow_system_public=False,
        )

    return PermissionDecision.deny(f"unknown access mode: {access_mode}")


def _matching_rule(
    rules: Iterable[PermissionRule],
    subject: PermissionSubject,
    roles: frozenset[str],
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    effect: str,
    now: datetime,
    misses: list[tuple[PermissionRule, str]] | None = None,
    owner_objects: bool = False,
) -> PermissionRule | None:
    """The first rule of ``effect`` that applies, or None.

    ``owner_objects`` (dron-1 only, see _subject_owns_object): an `owner`
    rule also matches the owner of the user object asked about, and a
    row-filtered `owner` allow passes the collection-level question
    (_owner_rule_waits_for_row).

    ``misses``, when given (evaluate_permission's trace), receives
    ``(rule, why)`` for each rule of ``effect`` passed over before the
    answer, ``why`` naming the first test it failed (MISS_REASONS). It is
    recorded at the very branches that skip the rule, so the explanation
    cannot disagree with the decision; with None nothing is recorded.
    """
    for rule in rules:
        if rule.effect != effect:
            continue
        if rule.not_applied and effect == "allow":
            if misses is not None:
                misses.append((rule, "not_applied"))
            continue  # fail closed: a widened allow grants nothing
        if not _rule_is_active(rule, now):
            if misses is not None:
                misses.append((rule, "inactive"))
            continue
        if not _action_matches(rule, action):
            if misses is not None:
                misses.append((rule, "action"))
            continue
        if not _resource_matches(rule, collection=collection, object_id=object_id):
            if misses is not None:
                misses.append((rule, "resource"))
            continue
        if not _principal_matches(rule.principal, subject, roles, record=record) and not (
                owner_objects and rule.principal == "owner"
                and _subject_owns_object(subject, object_id)) and not (
                effect == "allow" and _owner_rule_waits_for_row(rule, subject, action, collection,
                                                                object_id, record, dron_1=owner_objects)):
            if misses is not None:
                misses.append((rule, "principal"))
            continue
        if effect == "deny" and record is None and rule.row_filter:
            if misses is not None:
                misses.append((rule, "row_filter_needs_record"))
            # A filtered deny is about SOME rows, and the collection-level
            # question (a list, a search, a /ws subscribe: record=None) is
            # not about any row. Matching it there refused the whole list
            # with 403 while the same rule, asked per record, correctly hid
            # only the rows its filter names -- for every principal except
            # `owner`, which already cannot match without a record
            # (bug-reports/2026-11-28-06-14-55). Every collection-level
            # caller re-asks per row before returning one (lists, search,
            # realtime delivery, the pre-lookup write gate), which is where
            # this rule now applies. An allow's filter is handed back on the
            # decision for the same reason; a deny's needs no handing back,
            # because the per-row check re-runs this loop with the record.
            continue
        if (
            record is not None
            and rule.row_filter
            and not _record_matches_filter(
                record, rule.row_filter, subject, collection=collection, unknown=(effect == "deny"))
        ):
            if misses is not None:
                misses.append((rule, "row_filter"))
            continue
        return rule
    return None


def _owner_rule_waits_for_row(
    rule: PermissionRule,
    subject: PermissionSubject,
    action: str,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    *,
    dron_1: bool,
) -> bool:
    """Does an `owner` allow rule let this collection-level question through
    to the per-row check?

    THE PROBLEM (DRON A5's prerequisite, reproduced). An allow rule for the
    `owner` principal is about rows, like a rule filtered on
    `{"owner_id": "$user_id"}`, but it could not pass the question the
    record API asks before it looks a row up (a list, a search, a /ws
    subscribe, the pre-lookup write gate: collection, no record, no object):
    `owner` needs a record to match, so the question found no rule and
    answered 403. `{"effect": "allow", "principal": "owner", "actions":
    ["update"], "collection": "notes"}` therefore let nobody update their
    own note through the API, and a list was refused outright, while the
    same rule asked per row said yes. Under legacy it went unnoticed: no
    shipped rule names `owner`, and object_access, which asks no
    collection-level question, said yes. Under dron-1, where an `owner`
    rule is how an operator gives owners what the fallback used to, it
    would have locked every owner out of the record API.

    THE ANSWER. Treat it as the filtered allow it is: the collection-level
    question lets a signed-in subject through, and every such caller asks
    again per row before it shows or changes one (the same contract the
    filtered allow and deny rules rely on, _matching_rule), where the rule
    matches only the rows the subject owns. It never grants a row: with a
    record (or an object) the rule is judged on ownership as before.

    Not for `create`: a create is decided on the row as sent, so the record
    API never asks it without one, and a record-less create question is
    what objects ask as "may this person approve" (app-counter), which this
    must not widen. Not for an anonymous subject, who owns nothing. Not
    for a question with no collection either (nothing to defer to), nor one
    about an object: a system object named like the collection
    (``notes_x``) under an `owner` rule on ``notes`` would otherwise run for
    every signed-in user.

    UNDER LEGACY, ONLY AN UNFILTERED RULE (security review of A5, MED-1,
    reproduced). Letting a row-filtered `owner` rule through loosened
    legacy: `allow owner update notes row_filter {"content": "draft"}`
    passed the gate, the row check found a non-draft outside the filter,
    and the owner fallback then granted it anyway -- an owner could edit
    every note of theirs through the API where before the whole route said
    403. An unfiltered rule opens only what the fallback grants per row
    anyway, so letting it through changes nothing but the 403. A filtered
    one keeps its pre-A5 behaviour exactly under legacy (the save warns
    that it only takes effect under dron-1: object_permission_store). Under
    dron-1 there is no fallback, so every `owner` allow is let through and
    the filter decides each row."""
    return (
        rule.principal == "owner"
        and (dron_1 or not rule.row_filter)
        and record is None
        and object_id is None
        and collection is not None
        and action != CREATE
        and subject.is_authenticated
    )


# --- the restrictive effect: require ---------------------------------------
#
# THE PROBLEM (DRON decision A2). DRON had
# no way to say "this must hold for everyone". An author fencing tenants
# wrote a deny:
#
#     {"effect": "deny", "principal": "registered", "actions": ["read"],
#      "collection": "invoices",
#      "row_filter": {"account_id": {"op": "ne", "value": "$account_id"}}}
#
# and a signed-in user with NO account read every invoice that has no
# account_id: `ne` against a variable that resolved to nothing does not
# hold for a blank or missing field, so the deny never applied to those
# rows, and any allow (or the access mode, or the owner fallback) let them
# through. A deny's filter names the rows to drop, so a gap in it is a
# leak; a fence has to name the rows to KEEP.
#
# THE ANSWER. `"effect": "require"`: a row the rule's principal reaches
# must match its row_filter, whoever grants the row. It never grants. It is
# Postgres's restrictive row-level-security policy (ANDed over the
# permissive ones) and Cedar's forbid-unless. In the engine's order it comes
# right after the denies: admin roles bypass it (as they bypass every rule),
# and it refuses before the access mode, any allow or the owner fallback is
# asked.
#
#   - A missing field refuses: a field the row does not hold, holds as
#     None, or holds blank fails every condition, whatever the operator --
#     `ne` included, which is the operator the hole above came through.
#     Blank counts as missing because a records file holds a column only
#     once some record was written with it, so "missing" and "blank" are
#     the same fact on disk at different times; a fence must not open when
#     a column first appears.
#   - An ordered condition that cannot be judged (a date bound against
#     text) does not hold: it refuses (`unknown=False`, as for an allow).
#   - With no record (the collection question: a list, a search, a /ws
#     subscribe, a write's pre-lookup gate) a filtered require waits for
#     the row, as a filtered deny does: the question is not about any row.
#     Every such caller asks again per row before it shows or changes one
#     (docs/permissions-model.md, "Require rules and reads"), and that is
#     where this refuses. The planner (plan_row_filter) ignores require
#     rules: ignoring a narrowing rule keeps its candidates a superset.
#   - Writes: a create is decided on the row as sent, an update on the
#     stored row AND on the row as it would be, a delete on the stored row,
#     and storage asks failing_require once more of the row exactly as it
#     will write it, after the pre-write hook and computed fields
#     (object_records' row_check) -- so a write can neither reach a row
#     outside the fence nor move one out of it.
#   - Code that reads storage without check_permission per row applies the
#     require step alone through object_access.Access (fenced,
#     within_requires, row_check), which calls failing_require below.
#
# The declaration (check_rule_declaration) holds a require to the shape
# that means something: a non-empty row_filter, a collection, no object_id,
# no fields / denied_fields / on_behalf, and not the owner_fallback marker.

_REQUIRE_UNMET = "the row does not meet a required condition"

# rules tuple id -> (that tuple, its require rules). A list of 10,000 rows
# asks the engine 10,000 times with one policy; this saves scanning every
# rule a third time per row for a policy that has no require rule at all.
# Keyed by identity and checked with `is`, bounded, and only for tuples
# (a tuple cannot change under the cache; a list could).
_REQUIRE_RULES_CACHE: dict[int, tuple[tuple[PermissionRule, ...], tuple[PermissionRule, ...]]] = {}
_REQUIRE_RULES_CACHE_MAX = 64


def _require_rules(rules: Iterable[PermissionRule]) -> tuple[PermissionRule, ...]:
    if not isinstance(rules, tuple):
        return tuple(rule for rule in rules if rule.effect == "require")
    hit = _REQUIRE_RULES_CACHE.get(id(rules))
    if hit is not None and hit[0] is rules:
        return hit[1]
    found = tuple(rule for rule in rules if rule.effect == "require")
    if len(_REQUIRE_RULES_CACHE) >= _REQUIRE_RULES_CACHE_MAX:
        _REQUIRE_RULES_CACHE.clear()
    _REQUIRE_RULES_CACHE[id(rules)] = (rules, found)
    return found


def _failing_require(
    rules: Iterable[PermissionRule],
    subject: PermissionSubject,
    roles: frozenset[str],
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    now: datetime,
    misses: list[tuple[PermissionRule, str]] | None = None,
) -> PermissionRule | None:
    """The first require rule that applies and that the record does not
    meet, or None. Applies: active now, the action, the resource and the
    principal match (``_matching_rule``'s tests, in its order). ``misses``
    gets each require rule passed over and why, as there."""
    for rule in rules:
        if rule.effect != "require":
            continue
        broken = rule.broken
        miss = _require_miss(rule, subject, roles, action, collection=collection,
                             object_id=object_id, record=record, now=now)
        if miss is not None:
            if misses is not None:
                misses.append((rule, miss))
            continue
        if (rule.row_filter or "row_filter" in broken) and record is None:
            if misses is not None:
                misses.append((rule, "row_filter_needs_record"))
            continue
        if "row_filter" in broken:
            return rule  # a filter the engine cannot read: no row meets it
        if record is None or _require_holds(record, rule.row_filter, subject, collection=collection):
            if misses is not None:
                misses.append((rule, "row_filter_holds"))
            continue
        return rule
    return None


def _require_miss(
    rule: PermissionRule,
    subject: PermissionSubject,
    roles: frozenset[str],
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    now: datetime,
    owner_reaches: bool = False,
) -> str | None:
    """Why the require ``rule`` does not reach this subject, action and
    resource ("inactive", "action", "resource", "principal"), or None when it
    does. The one reading of a require's reach, broken keys read the strict
    way (PermissionRule.broken): the engine's require step and every helper
    that asks whether a require could refuse a row (subject_reads_every_row)
    call this, so they cannot disagree. ``owner_reaches``: count an `owner`
    principal as reaching the subject when there is no row to test it on."""
    broken = rule.broken
    if not (broken & _WINDOW_KEYS) and not _rule_is_active(rule, now):
        return "inactive"
    if "actions" not in broken and not _action_matches(rule, action):
        return "action"
    if not _resource_matches(rule, collection=collection,
                             object_id=rule.object_id if "object_id" in broken else object_id):
        return "resource"
    if "principal" in broken or (owner_reaches and rule.principal == "owner"):
        return None
    if not _principal_matches(rule.principal, subject, roles, record=record):
        return "principal"
    return None


def _require_holds(
    record: Mapping[str, Any],
    row_filter: Mapping[str, Any],
    subject: PermissionSubject,
    *,
    collection: str | None,
) -> bool:
    """Does ``record`` meet a require rule's filter? Every condition must
    hold, and a missing, None or blank field holds none (see above)."""
    for key, expected in row_filter.items():
        actual = _string_value(record.get(key))
        if actual is None or not actual.strip():
            return False
        for condition in _iter_conditions(expected):
            op, raw_value = _condition_op_value(condition)
            resolved = _resolve_filter_value(raw_value, subject, collection=collection)
            if _unresolved_variable(raw_value, resolved):
                return False
            if not _condition_matches(op, actual, resolved, unknown=False):
                return False
    return True


def _unresolved_variable(raw_value: Any, resolved: Any) -> bool:
    """Is ``raw_value`` a $-variable that resolved to nothing for this
    subject: None, blank, or left as written (not a variable the engine
    knows)? A require condition on one holds for no row, whatever the
    operator: `{"op": "ne", "value": "$account_id"}` must not let a user
    with no account through. A set-valued variable that resolves to an
    empty set is an answer ("none"), not nothing, and is judged as one."""
    if not (isinstance(raw_value, str) and raw_value.startswith("$")):
        return False
    if resolved is None or resolved == raw_value:
        return True
    return isinstance(resolved, str) and not resolved.strip()


_WINDOW_KEYS = frozenset({"valid_from", "expires_at"})
# The rule keys whose serious mistake _mark_broken_requires records. An
# unknown key that is a misspelling of row_filter counts as row_filter.
_BROKEN_REQUIRE_KEYS = frozenset({"row_filter", "object_id", "principal", "actions"}) | _WINDOW_KEYS


def _mark_broken_requires(rules: tuple[PermissionRule, ...], payloads: Any) -> tuple[PermissionRule, ...]:
    """``rules`` with every require that has a serious finding marked
    ``broken`` (see PermissionRule.broken). Always, not only under
    DBBASIC_POLICY_FAIL_CLOSED_WIDENED_ALLOWS: that setting exists because
    switching off a widened ALLOW takes something away from someone, while
    reading a broken require strictly only refuses, and a fence that quietly
    refuses nothing is the failure require exists to prevent. Admin roles
    are decided before any require, so this can never lock an admin out.
    Returns ``rules`` itself when no rule is a require (the common case)."""
    if not any(rule.effect == "require" for rule in rules):
        return rules
    marked = []
    for rule, payload in zip(rules, payloads):
        if rule.effect != "require" or not isinstance(payload, Mapping):
            marked.append(rule)
            continue
        broken = set()
        for key, message in rule_declaration_problems({**payload, "effect": "require"}):
            serious, _today, _fix = _explain_require_problem(key, message)
            if not serious:
                continue
            if key not in RULE_KEYS:
                key = "row_filter"  # the only unknown key _explain_require_problem calls serious
            if key in _BROKEN_REQUIRE_KEYS:
                broken.add(key)
        marked.append(replace(rule, broken=frozenset(broken)) if broken else rule)
    return tuple(marked)


def failing_require(
    subject: PermissionSubject | None,
    action: str,
    *,
    policy: PermissionPolicy | None,
    collection: str,
    record: Mapping[str, Any],
    now: datetime | None = None,
) -> PermissionRule | None:
    """The require rule ``record`` does not meet for ``subject`` doing
    ``action`` on ``collection``, or None when it meets every one that
    applies (or an admin role passes them all).

    The engine's own require step, alone: for code that reads or writes
    rows WITHOUT asking check_permission for each (an owner-scoped fold, an
    object whose own check is stricter than the rules), so a fence holds
    there too. It is not a grant: None says only that no require refuses
    the row. A policy that is None fails closed with ValueError, as the
    caller must refuse anyway."""
    if policy is None:
        raise ValueError("no permission policy, so whether a require refuses this row cannot be known")
    rules = _require_rules(policy.rules)
    if not rules:
        return None
    actor = subject or PermissionSubject.anonymous()
    roles = _subject_roles(actor, policy)
    if _has_admin_role(roles, policy):
        return None
    return _failing_require(rules, actor, roles, action.lower(), collection=collection, object_id=None,
                            record=record, now=now or datetime.now(timezone.utc))


def has_require_rules(policy: PermissionPolicy | None) -> bool:
    """Does ``policy`` hold any require rule? (None: unknown, so True.)"""
    return policy is None or bool(_require_rules(policy.rules))


def _rule_is_active(rule: PermissionRule, now: datetime) -> bool:
    checked_at = _normalize_datetime(now)

    if rule.valid_from is not None:
        valid_from = _parse_timestamp(rule.valid_from)
        if valid_from is None or checked_at < valid_from:
            return False

    if rule.expires_at is not None:
        expires_at = _parse_timestamp(rule.expires_at)
        if expires_at is None or checked_at >= expires_at:
            return False

    return True


def _action_matches(rule: PermissionRule, action: str) -> bool:
    return "*" in rule.actions or action in rule.actions


def _resource_matches(
    rule: PermissionRule,
    *,
    collection: str | None,
    object_id: str | None,
) -> bool:
    if rule.collection is not None and rule.collection != collection:
        return False
    if rule.object_id is not None and rule.object_id != object_id:
        return False
    return True


# ---------------------------------------------------------------------------
# Row-filter pushdown: which rows does a permission-filtered LIST have to
# look at?
#
# THE PROBLEM. A list of a collection calls check_permission once per row of
# the WHOLE collection, and each call walks every rule twice (_matching_rule,
# a deny pass and an allow pass). Measured at 1,000 users / 10,000 notes in a
# full install (246 rules): 10,044 calls, ~94% of a 375 ms request, for a
# user who can see forty rows. /api/search does it across every collection.
#
# THE ANSWER. Before the loop, derive from the policy and the subject ALONE
# a set of equality lookups -- "owner_id is u7", "project_id is one of
# p1, p2", "is_public is true" -- whose rows are a SUPERSET of everything
# the engine would allow. A per-field index (object_records) turns the
# lookups into row positions; the caller then runs the real, unmodified
# check_permission on those candidates only. The engine stays the final
# authority on every row that is returned, so a bug here can never SHOW a
# row. It can HIDE one, silently, which is what tests/
# test_row_filter_pushdown.py exists to catch: random policies, every
# shipped rule, and a set of deliberately broken planners that the
# differential must notice.
#
# WHY IT LIVES HERE and not beside the index or in the server: it has to
# agree with _matching_rule about five things -- which rules apply to a
# subject, the order admin -> deny -> access mode -> allow -> owner
# fallback, the owner keys, which operators are equality-shaped, and what
# `eq` / `in` match. A planner in another module mirrors those; a mirror
# drifts (the prototype's own tripwire did not notice the engine's
# fail-closed fix to scalar `eq`). So this calls the engine's functions
# (_rule_is_active, _action_matches, _resource_matches, _principal_matches,
# _access_mode_decision, _iter_conditions, _condition_op_value,
# _resolve_filter_value, _equality_match_values) and reads its constants
# (OWNER_KEYS, OWNER_ACTIONS, FILTER_OPERATORS, _EQUALITY_FILTER_OPERATORS)
# instead of restating them. It does no IO and knows nothing about the
# index: it only describes lookups.
#
# WHAT WAS REJECTED.
#   - Narrowing on deny rules. Ignoring a deny is always a superset, and a
#     deny's filter says which rows to drop, which an equality index cannot
#     subtract from an unknown set. The one exact case kept: an unfiltered,
#     non-owner deny that matches the subject denies every row.
#   - A "rows lacking the field" bucket. The engine once matched `eq`
#     against an unresolved variable to every such row; it no longer does
#     (see _condition_matches), so no lookup needs one.
#   - Treating `ne` or a range as indexable. `ne` is a complement and is
#     NOT `not eq` (tests/test_permission_missing_column.py); a rule with
#     nothing but those falls back to all rows.
#   - Guessing. Every case this does not recognise returns "all rows",
#     which is exactly today's behaviour and cost.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RowFilterPlan:
    """Which rows a permission-filtered list has to run the engine on.

    ``groups is None`` means EVERY row (the fallback: today's behaviour).
    Otherwise the candidates are the union, over the groups, of one option
    from each group:

    - a GROUP is one way a row can come to be allowed: the owner fallback,
      or one allow rule that applies to the subject;
    - an OPTION is a tuple of ``(field, values)`` lookups, a row being a
      candidate when ``str(row[field])`` is in ``values`` for ANY of them.
      Each option of a group is, on its own, a superset of the rows that
      group can allow (any one of a rule's ANDed conditions is), so the
      reader picks whichever option it can index most cheaply and falls
      back to every row if it can index none of a group's options.

    ``groups == ()`` is zero candidates: nothing can be allowed.

    A plan is only a superset for the (subject, action, policy, collection)
    it was made for, and -- when rules carry time windows -- for the ``now``
    it was given: see ``plan_row_filter``.
    """

    groups: tuple[tuple[tuple[tuple[str, frozenset[str]], ...], ...], ...] | None
    reason: str = ""

    @property
    def all_rows(self) -> bool:
        return self.groups is None

    def fields(self) -> frozenset[str]:
        """Every field some option looks up (what an index may be asked for)."""
        return frozenset(
            name
            for group in self.groups or ()
            for option in group
            for name, _values in option
        )


def plan_row_filter(
    subject: PermissionSubject | None,
    action: str,
    *,
    policy: PermissionPolicy | None,
    collection: str | None,
    now: datetime | None = None,
) -> RowFilterPlan:
    """Describe a superset of the rows ``check_permission(record=row)`` allows.

    For a LIST only: no object id, and the per-row checks must be made with
    the same subject, action, policy and collection.

    ``now``: pass the SAME datetime the per-row checks will be given and
    time-windowed rules are planned exactly. Pass None and they are planned
    conservatively -- an allow rule that could be active at some instant
    widens the plan, and a deny rule with a window never short-circuits --
    which stays a superset whatever time the checks run at.

    Falls back to all rows (``groups is None``) when:
      1. there is no explicit policy; the subject has an admin role; or the
         access mode allows the action with no rule at all (public /
         registered / subscription reads);
      2. an allow rule that applies has no row filter and a non-owner
         principal (the subject sees everything);
      3. an allow rule that applies has only `ne` / range conditions;
      4. ANY filter in the policy uses an unknown operator: the engine
         raises ValueError when a row reaches it, and the same rows must
         reach it;
      5. the subject or policy is not shaped like something
         subject_from_dict / policy_from_dict / a session produces;
      6. anything at all goes wrong while planning. This never raises.
    (The index adds two more, which are its business: a collection too big
    to cache, and a field it cannot index -- object_records.)
    """
    try:
        return _plan_row_filter(subject, action, policy=policy, collection=collection, now=now)
    except Exception as exc:  # noqa: BLE001 - never be the reason a request differs
        return RowFilterPlan(None, f"planner error: {type(exc).__name__}: {exc}")


def _plan_row_filter(
    subject: PermissionSubject | None,
    action: str,
    *,
    policy: PermissionPolicy | None,
    collection: str | None,
    now: datetime | None,
) -> RowFilterPlan:
    if policy is None:
        return RowFilterPlan(None, "no explicit policy")
    actor = subject or PermissionSubject.anonymous()
    problem = _plan_shape_problem(actor, action, policy, collection, now)
    if problem:
        return RowFilterPlan(None, f"unrecognised shape: {problem}")
    if _plan_policy_has_unknown_operator(policy):
        return RowFilterPlan(None, "policy contains an unknown filter operator")

    normalized_action = action.lower()
    roles = _subject_roles(actor, policy)
    if _has_admin_role(roles, policy):
        return RowFilterPlan(None, "admin role")

    # Deny runs before the access mode and before any allow rule, so an
    # unfiltered deny that matches the subject denies every row. Only that
    # shape: a deny with a row filter, or for the `owner` principal, depends
    # on the row.
    for rule in policy.rules:
        if rule.effect != "deny" or rule.row_filter or rule.principal == "owner":
            continue
        if (
            _plan_rule_certainly_active(rule, now)
            and _plan_static_match(rule, normalized_action, collection)
            and _principal_matches(rule.principal, actor, roles, record=None)
        ):
            return RowFilterPlan((), "an unfiltered deny rule matches the subject")

    if _plan_mode_allows_without_rules(actor, policy, normalized_action, collection):
        return RowFilterPlan(None, f"access mode {policy.access_mode} allows {normalized_action} without a rule")

    groups: list[tuple[tuple[tuple[str, frozenset[str]], ...], ...]] = []
    fallback_group = _plan_owner_fallback_group(actor, normalized_action)
    if fallback_group is not None:
        groups.append(fallback_group)

    for number, rule in enumerate(policy.rules):
        if (
            rule.effect != "allow"
            or rule.not_applied
            or not _plan_rule_possibly_active(rule, now)
            or not _plan_static_match(rule, normalized_action, collection)
        ):
            continue
        options: list[tuple[tuple[str, frozenset[str]], ...]] = []
        if rule.principal == "owner":
            if actor.user_id is None:
                continue  # _subject_owns is False for every row
            options.append(_plan_owner_option(actor.user_id))
        elif not _principal_matches(rule.principal, actor, roles, record=None):
            continue
        for field_name, expected in rule.row_filter.items():
            for condition in _iter_conditions(expected):
                operator, raw_value = _condition_op_value(condition)
                resolved = _resolve_filter_value(raw_value, actor, collection=collection)
                values = _plan_condition_values(operator, resolved)
                if values is not None:
                    # Any ONE of a rule's ANDed conditions is a superset of
                    # the rule; the engine checks the rest.
                    options.append(((field_name, values),))
        if not options:
            return RowFilterPlan(
                None, f"allow rule #{number} ({rule.principal}) has no equality condition to index"
            )
        groups.append(tuple(options))

    return RowFilterPlan(tuple(groups), "indexed")


def _plan_owner_option(user_id: str) -> tuple[tuple[str, frozenset[str]], ...]:
    """The rows `_subject_owns` is True for: any owner key holding the user id."""
    owner = frozenset((user_id,))
    return tuple((key, owner) for key in OWNER_KEYS)


def _plan_owner_fallback_group(
    actor: PermissionSubject, action: str
) -> tuple[tuple[tuple[str, frozenset[str]], ...], ...] | None:
    """`_owner_fallback` allows an owned row with no rule at all."""
    if actor.user_id is None or action not in OWNER_ACTIONS:
        return None
    return (_plan_owner_option(actor.user_id),)


def _plan_condition_values(op: str, resolved: Any) -> frozenset[str] | None:
    """The values an index lookup needs for one condition, or None when the
    condition is not equality-shaped (`ne`, a range) and cannot be indexed."""
    if op not in _EQUALITY_FILTER_OPERATORS:
        return None
    return frozenset(_equality_match_values(op, resolved))


def _plan_policy_has_unknown_operator(policy: PermissionPolicy) -> bool:
    for rule in policy.rules:
        for expected in rule.row_filter.values():
            for condition in _iter_conditions(expected):
                if _condition_op_value(condition)[0] not in FILTER_OPERATORS:
                    return True
    return False


def _plan_mode_allows_without_rules(
    actor: PermissionSubject, policy: PermissionPolicy, action: str, collection: str | None
) -> bool:
    """Would check_permission allow every row no deny rule matches?"""
    return _access_mode_decision(
        actor, policy.access_mode, action, collection=collection, object_id=None
    ).allowed


def _plan_static_match(rule: PermissionRule, action: str, collection: str | None) -> bool:
    """The parts of _matching_rule that depend on neither the row nor the subject."""
    return _action_matches(rule, action) and _resource_matches(
        rule, collection=collection, object_id=None
    )


def _plan_rule_possibly_active(rule: PermissionRule, now: datetime | None) -> bool:
    """May this rule be active when the engine evaluates a row?"""
    if now is not None:
        return _rule_is_active(rule, now)  # the caller pins the same `now` for the checks
    for stamp in (rule.valid_from, rule.expires_at):
        if stamp is not None and _parse_timestamp(stamp) is None:
            return False  # unparseable: _rule_is_active is False at every instant
    return True


def _plan_rule_certainly_active(rule: PermissionRule, now: datetime | None) -> bool:
    if now is not None:
        return _rule_is_active(rule, now)
    return rule.valid_from is None and rule.expires_at is None


_PLAN_SEQUENCES = (tuple, list)


def _plan_shape_problem(
    subject: Any, action: Any, policy: Any, collection: Any, now: Any
) -> str | None:
    """Refuse anything policy_from_dict / subject_from_dict / a session could
    not have produced.

    With these shapes the engine has exactly one way to raise while it
    filters rows -- an unknown operator, handled separately -- so a
    narrowed row set cannot swallow an error the full scan would have
    raised. (A Python caller can build a policy the JSON loaders never
    would; such a policy is simply not planned.)
    """
    if not isinstance(action, str):
        return "action is not a string"
    if collection is not None and not isinstance(collection, str):
        return "collection is not a string"
    if now is not None and not isinstance(now, datetime):
        return "now is not a datetime"
    if not isinstance(subject, PermissionSubject):
        return "subject is not a PermissionSubject"
    if subject.user_id is not None and not isinstance(subject.user_id, str):
        return "subject.user_id is not a string"
    if subject.account_id is not None and not isinstance(subject.account_id, str):
        return "subject.account_id is not a string"
    for name in ("roles", "subscriptions", "project_ids", "owned_project_ids", "writable_project_ids"):
        value = getattr(subject, name)
        if not isinstance(value, _PLAN_SEQUENCES) or not all(isinstance(item, str) for item in value):
            return f"subject.{name} is not a sequence of strings"
    for name in ("shared_records", "writable_shared_records"):
        value = getattr(subject, name)
        if not isinstance(value, Mapping) or not all(
            isinstance(item, _PLAN_SEQUENCES) for item in value.values()
        ):
            return f"subject.{name} is not a mapping of sequences"
    if not isinstance(policy, PermissionPolicy):
        return "policy is not a PermissionPolicy"
    if not isinstance(policy.access_mode, str):
        return "access_mode is not a string"
    if not isinstance(policy.admin_roles, _PLAN_SEQUENCES) or not all(
        isinstance(role, str) for role in policy.admin_roles
    ):
        return "admin_roles is not a sequence of strings"
    if not isinstance(policy.user_roles, Mapping) or not all(
        isinstance(value, _PLAN_SEQUENCES) and all(isinstance(role, str) for role in value)
        for value in policy.user_roles.values()
    ):
        return "user_roles is not a mapping of string sequences"
    if not isinstance(policy.rules, _PLAN_SEQUENCES):
        return "rules is not a sequence"
    for rule in policy.rules:
        if not isinstance(rule, PermissionRule):
            return "a rule is not a PermissionRule"
        if not isinstance(rule.effect, str) or not isinstance(rule.principal, str):
            return "rule effect/principal is not a string"
        if not isinstance(rule.actions, (frozenset, set, tuple, list)):
            return "rule.actions is not a collection"
        if rule.collection is not None and not isinstance(rule.collection, str):
            return "rule.collection is not a string"
        if rule.object_id is not None and not isinstance(rule.object_id, str):
            return "rule.object_id is not a string"
        if not isinstance(rule.row_filter, Mapping) or not all(
            isinstance(key, str) for key in rule.row_filter
        ):
            return "rule.row_filter is not a mapping with string keys"
        for stamp in (rule.valid_from, rule.expires_at):
            if stamp is not None and not isinstance(stamp, str):
                return "rule time window is not a string"
    return None


def _principal_matches(
    principal: str,
    subject: PermissionSubject,
    roles: frozenset[str],
    *,
    record: Mapping[str, Any] | None,
) -> bool:
    if principal == "public":
        return True
    if principal == "registered":
        return subject.is_authenticated
    if principal == "owner":
        return _subject_owns(subject, record=record)
    if principal == OWNER_FALLBACK:
        # Not a subject: see _owner_fallback_opt_out. Said out loud so the
        # deny pass visibly skips these rules rather than by falling through.
        return False
    if principal.startswith("role:"):
        return principal.removeprefix("role:") in roles
    if principal.startswith("user:"):
        return subject.user_id == principal.removeprefix("user:")
    if principal.startswith("account:"):
        return subject.account_id == principal.removeprefix("account:")
    if principal.startswith("subscription:"):
        return principal.removeprefix("subscription:") in subject.subscriptions
    return False


def _owner_fallback(
    subject: PermissionSubject,
    action: str,
    *,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    allow_system_public: bool = True,
) -> PermissionDecision:
    if object_id:
        parsed = parse_user_object_id(object_id)
        if parsed is None and allow_system_public and action in PUBLIC_READ_ACTIONS:
            return PermissionDecision.allow("system object public read")
        if parsed is not None and subject.user_id == str(parsed[0]) and action in OWNER_ACTIONS:
            return PermissionDecision.allow("object owner")

    if record is not None and _subject_owns(subject, record=record) and action in OWNER_ACTIONS:
        return PermissionDecision.allow("record owner")

    return PermissionDecision.deny("not owner")


def _owner_fallback_opt_out(
    rules: Iterable[PermissionRule],
    subject: PermissionSubject,
    action: str,
    *,
    collection: str | None,
    object_id: str | None,
    record: Mapping[str, Any] | None,
    now: datetime,
) -> PermissionRule | None:
    """The rule, if any, that switches the owner fallback off for this check.

    THE PROBLEM. The fallback is the engine's last resort: with no rule
    matching, whoever a record's owner key names may read, update, delete
    (OWNER_ACTIONS). So a package that grants only READ on a collection --
    template_runs: "the absence of update is the enforcement of the state
    machine"; wallet_entries: "No create/update/delete" -- enforced nothing
    by that absence. Asked about the owner's own row, the engine said yes.
    The record API usually never got to ask (its pre-lookup, collection-
    level question has no record, so no fallback, so a 403); it did as soon
    as any other allow rule for the action let the subject past that
    question, and object_access -- which every page, action and hook that
    reads storage is being moved onto -- always did.

    THE ANSWER is a rule a package ships beside its grants::

        {"effect": "deny", "principal": "owner_fallback",
         "actions": ["update", "delete"], "collection": "template_runs"}

    It is consulted HERE and nowhere else: after the allow pass has found
    nothing, and only when the fallback would otherwise have allowed. That
    placement is the whole design. An explicit grant is found first and
    still grants, so "owners may edit their own drafts" beside an opt-out
    keeps working and nobody who relies on a grant can be broken by one;
    admins were decided before any rule; in-process writers never ask.

    WHAT WAS REJECTED.
      - Changing the default ("no fallback once a collection has rules").
        The fallback is documented (docs/permissions-model.md, the decision
        flowchart and Ownership) and tested as applying after rules
        (tests/test_object_access.py, test_permission_missing_column.py),
        and it is today the only thing granting an owner update or delete
        on the collections tests/test_owner_fallback_opt_out.py lists in
        FALLBACK_ONLY. Changing what every owner may do was the project
        owner's call to make, not a side effect of fixing template_runs --
        and they made it for dron-1 only (A5: no implicit owner fallback,
        _evaluate), where this opt-out has nothing left to switch off.
      - An ordinary `deny registered update`. Deny runs first and beats
        every allow, so it would also silence a role grant an operator adds
        later, or an owner grant another package version adds -- the
        opposite of "only what the rules say".
      - A schema flag. The engine is pure and is handed a policy, not
        schemas; every caller would have had to learn to fetch one.

    Matching follows `_matching_rule`: time window, action (or `*`),
    resource (a rule naming neither a collection nor an object covers the
    whole policy), and a row filter, which limits the opt-out to the rows
    it names and so never applies to a check that has no record.

    Not covered: `private` access mode, where ownership of a `u_<id>_...`
    object is the access mode's own decision rather than the fallback.
    Records are unaffected by that (the mode never sees the record).

    The row-filter planner is deliberately not told. It goes on proposing
    the owner's rows, which stays a superset; this function, through
    check_permission, still decides each one.
    """
    for rule in rules:
        if rule.effect != "deny" or rule.principal != OWNER_FALLBACK:
            continue
        if not _rule_is_active(rule, now):
            continue
        if not _action_matches(rule, action):
            continue
        if not _resource_matches(rule, collection=collection, object_id=object_id):
            continue
        if rule.row_filter and (
            record is None
            or not _record_matches_filter(record, rule.row_filter, subject, collection=collection, unknown=True)
        ):
            continue
        return rule
    return None


def _subject_owns_object(subject: PermissionSubject, object_id: str | None) -> bool:
    """Is ``object_id`` one of the subject's user objects (``u_<id>_...``)?

    Under dron-1 only (``owner_objects`` in _matching_rule), an `owner`
    rule matches this as well as a row the subject owns. The fallback
    treated both as ownership; with the fallback gone (A5) a rule must be
    able to give either back, and without this nothing an operator could
    write would let a person run or read their own user objects except a
    rule per user per object. Under legacy `owner` keeps meaning the row
    only (the fallback grants the object), so no legacy decision moves."""
    if not object_id or subject.user_id is None:
        return False
    parsed = parse_user_object_id(object_id)
    return parsed is not None and str(parsed[0]) == subject.user_id


def _subject_owns(
    subject: PermissionSubject,
    *,
    record: Mapping[str, Any] | None,
) -> bool:
    if record is None or subject.user_id is None:
        return False

    for key in OWNER_KEYS:
        if _string_value(record.get(key)) == subject.user_id:
            return True

    return False


def _record_matches_filter(
    record: Mapping[str, Any],
    row_filter: Mapping[str, Any],
    subject: PermissionSubject,
    *,
    collection: str | None = None,
    unknown: bool = False,
) -> bool:
    """Every condition holds. ``unknown=True`` is for a filter that REFUSES
    when it matches (a deny rule, the owner-fallback opt-out): an ordered
    condition that cannot be judged then counts as holding, so the refusal
    stands rather than turning into "no match, so allowed". Conditions are
    ANDed, so a deny's other conditions still decide: one that is plainly
    false (another owner, a status the deny does not name) still spares
    the row. Everything else (allow rules, transition guards, attention
    counts, list filters) keeps the default: cannot judge, does not match."""
    for key, expected in row_filter.items():
        actual = _string_value(record.get(key))
        for condition in _iter_conditions(expected):
            op, raw_value = _condition_op_value(condition)
            resolved = _resolve_filter_value(raw_value, subject, collection=collection)
            if not _condition_matches(op, actual, resolved, unknown=unknown):
                return False
    return True


def _is_condition(value: Any) -> bool:
    return isinstance(value, Mapping) and "op" in value


def _iter_conditions(expected: Any) -> list[Any]:
    """Split one row_filter value into its ANDed conditions.

    A list is only ever treated as multiple conditions when EVERY item is
    condition-shaped (``{"op": ...}``) -- anything else (a literal, a
    $-variable string, one condition, or a $-variable already resolved to
    a tuple by a caller) stays a single condition, so this never changes
    behavior for the pre-existing row-filter/transition-guard callers,
    none of which ever pass a list.
    """
    if isinstance(expected, list) and expected and all(_is_condition(item) for item in expected):
        return list(expected)
    return [expected]


def _condition_op_value(condition: Any) -> tuple[str, Any]:
    if _is_condition(condition):
        op = str(condition.get("op") or "eq").strip().lower() or "eq"
        return op, condition.get("value")
    return "eq", condition


def _equality_match_values(op: str, resolved: Any) -> Collection[str]:
    """The stored values that satisfy one equality-shaped condition.

    For ``op`` in ``_EQUALITY_FILTER_OPERATORS`` a condition matches exactly
    when the field is present (not missing, not None) AND its string value
    is in the set returned here. That sentence is the whole equality and
    membership contract, and this is its ONE implementation: the evaluator
    (``_condition_matches``) decides a row with it, and the row-filter
    planner (``plan_row_filter``) asks it which index buckets could hold a
    matching row. They cannot disagree about what `eq` means because
    neither of them knows.

    - ``in``: the non-None members, stringified; a scalar is a set of one.
    - ``eq`` against a tuple: the same. A tuple only ever arrives here as a
      $-variable that resolved to a membership set ($accessible_projects),
      which is the eq-with-tuple behavior row filters have always relied
      on. A LIST is not that: a literal list is compared as one string.
    - ``eq`` against anything else: that one value, stringified -- and
      nothing at all when it is None. See the fail-closed note in
      ``_condition_matches``: a value that resolved to nothing matches no
      row, so there is deliberately no "rows lacking the field" member.

    Returns a container to test membership in (a set, or a tuple of at most
    one value for the scalar case: this runs once per condition per row on
    the unindexed path, and a one-element tuple costs what the plain `==`
    it replaced did).
    """
    if op == "in":
        members = resolved if isinstance(resolved, (tuple, list, set, frozenset)) else (resolved,)
    elif isinstance(resolved, tuple):
        members = resolved
    elif resolved is None:
        return ()
    else:
        return (str(resolved),)
    return {str(item) for item in members if item is not None}


def _condition_matches(op: str, actual: str | None, resolved: Any, *, unknown: bool = False) -> bool:
    """Does one condition hold? ``unknown`` is the answer for an ordered
    condition that cannot be judged (``_ordered_condition_matches``): False
    where a match grants or selects something, True where it refuses."""
    if op == "in":
        allowed = _equality_match_values(op, resolved)
        return actual is not None and actual in allowed
    if op == "eq":
        # `actual is not None` is the fail-closed half of this line, and it
        # is what every other positive operator here already had (`in`, `eq`
        # against a set-valued $-variable, the ordered ops). Without it a
        # scalar that resolves to nothing -- $user_id for an anonymous
        # visitor, $account_id for a signed-in user with no account -- compared
        # None == None against a record that has no such key at all, and
        # the rule MATCHED: every row of a collection whose records.tsv
        # header lacks the column (a column exists only once some record
        # has been written with it) was readable, and updatable/deletable
        # where the rule said so. The same column present but empty was
        # always refused ("" != None), which is why this survived: the hole
        # closed itself the first time anyone wrote the field.
        #
        # Deliberately NOT "only when the value came from a $-variable": a
        # literal null is refused too. That literal was the same trap
        # (matches every row until the column first appears, then none), is
        # undocumented and untested, and the other filter parsers in the
        # repo (object_rollups, object_materialize) reject a null filter
        # value outright. One rule with no provenance to track is also the
        # only one an index planner can mirror without a "rows lacking the
        # field" bucket. `ne` is untouched: see tests/
        # test_permission_missing_column.py for the pinned table.
        #
        # The set itself comes from _equality_match_values (one value for a
        # scalar, none for a None, the members for a $-variable that
        # resolved to a tuple) so that the index planner asks the same
        # function instead of mirroring this line.
        return actual is not None and actual in _equality_match_values(op, resolved)
    if op == "ne":
        if isinstance(resolved, tuple):
            return actual is None or actual not in {_string_value(item) for item in resolved}
        return actual != _string_value(resolved)
    if op in _ORDERED_FILTER_OPERATORS:
        verdict = _ordered_condition_matches(op, actual, resolved)
        return unknown if verdict is None else verdict
    raise ValueError(f"Unknown filter operator: {op}")


def _ordered_condition_matches(op: str, actual: str | None, resolved: Any) -> bool | None:
    """One ordered condition: True, False, or None when it cannot be judged.

    None (UNKNOWN) is returned when there is nothing to compare: a field the
    row does not have, a bound that resolved to nothing or to a set, or a
    bound that is a number or a date while the stored value is not one of
    the same kind (blank, or text). The caller decides what UNKNOWN means,
    by what the condition is for (see ``_record_matches_filter``): an allow
    does not match, a deny holds. Before, every one of these answered
    "no match", which for a deny meant "allowed" -- a deny over dates
    refused nothing on a row stamped with a zone, because comparing a naive
    and an aware datetime raised TypeError and that was read as no match.
    """
    if actual is None or resolved is None or isinstance(resolved, (tuple, list, set, frozenset)):
        return None
    expected = str(resolved)
    left, right = _comparable_filter_pair(actual, expected)
    if left is None:
        return None
    try:
        if op == "gte":
            return left >= right
        if op == "lte":
            return left <= right
        if op == "gt":
            return left > right
        return left < right
    except TypeError:  # pragma: no cover - the pair is always one kind
        return None


def _comparable_filter_pair(actual: str, expected: str) -> tuple[Any, Any]:
    """Return both sides coerced to the same comparable type.

    Numbers first, then ISO dates and datetimes, both read in UTC (see
    ``_filter_datetime``), so any two of those order as instants and never
    raise. When neither parse fits both sides: a bound that is itself a
    number or a date cannot be compared with the stored value, and
    ``(None, None)`` says so; a bound that is plain text is compared with
    the stored text as text, which also orders zero-padded ISO text.
    """
    left_number, right_number = _filter_number(actual), _filter_number(expected)
    if left_number is not None and right_number is not None:
        return left_number, right_number
    left_time, right_time = _filter_datetime(actual), _filter_datetime(expected)
    if left_time is not None and right_time is not None:
        return left_time, right_time
    if right_number is not None or right_time is not None:
        return None, None
    return actual, expected


def _filter_number(value: str) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _filter_datetime(value: str) -> datetime | None:
    """An ISO date or datetime as an aware UTC instant, else None.

    The same reading as a rule's time window (``_parse_timestamp``, S91 of
    docs/dron-write-semantics.md) and as the engine's own stamps: a trailing
    ``Z`` is UTC, a value with no offset is UTC, and a date alone is UTC
    midnight. So a date bound and a ``created_at`` stamped with ``Z`` compare,
    which they did not while a date alone was read as a naive datetime.
    """
    try:
        return _normalize_datetime(datetime.fromisoformat(value.replace("Z", "+00:00")))
    except (TypeError, ValueError, OverflowError):
        return None


def _resolve_filter_value(value: Any, subject: PermissionSubject, *, collection: str | None = None) -> Any:
    if value == "$user_id":
        return subject.user_id
    if value == "$account_id":
        return subject.account_id
    if value == "$accessible_projects":
        return tuple(subject.project_ids)
    if value == "$owned_projects":
        return tuple(subject.owned_project_ids)
    if value == "$writable_projects":
        return tuple(subject.writable_project_ids)
    # Collection-aware sharing: the ids of THIS collection's records shared
    # with the subject (any grant, and write grants). Empty tuple when the
    # collection is unknown or nothing is shared -- so `{id: $shared_records}`
    # simply matches nothing rather than erroring or matching a same-id row in
    # a different collection.
    if value == "$shared_records":
        return tuple(subject.shared_records.get(collection, ())) if collection else ()
    if value == "$writable_shared_records":
        return tuple(subject.writable_shared_records.get(collection, ())) if collection else ()
    return value


def _subject_roles(subject: PermissionSubject, policy: PermissionPolicy) -> frozenset[str]:
    roles = set(subject.roles)
    if subject.user_id is not None:
        roles.update(policy.user_roles.get(subject.user_id, ()))
    return frozenset(roles)


def _has_admin_role(roles: frozenset[str], policy: PermissionPolicy) -> bool:
    return any(role in roles for role in policy.admin_roles)


def _string_value(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    raise ValueError(f"Expected string-compatible value, got {type(value).__name__}")


def _required_string(payload: Mapping[str, Any], key: str) -> str:
    if key not in payload:
        raise ValueError(f"Permission field '{key}' is required")
    value = _optional_string(payload[key])
    if value is None or not value:
        raise ValueError(f"Permission field '{key}' must be a non-empty string")
    return value


def _string_tuple(value: Any, field_name: str) -> tuple[str, ...]:
    return tuple(sorted(_string_set(value, field_name)))


def _string_set(value: Any, field_name: str) -> frozenset[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f"Permission field '{field_name}' must be a list of strings")

    values: set[str] = set()
    for item in value:
        string_value = _optional_string(item)
        if string_value is None or not string_value:
            raise ValueError(f"Permission field '{field_name}' contains an invalid value")
        values.add(string_value)
    return frozenset(values)


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _normalize_datetime(parsed)


def _normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
