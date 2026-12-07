"""The answer to "why would this person be allowed, or refused?" (DRON A7).

THE PROBLEM. The engine has been able to say how it reached a decision
since step 1 of DRON (object_permissions.evaluate_permission with
``trace=True``), but nothing served it: an operator asking why a customer
could not open an invoice had to read the policy file and run the engine
in their head, in its order, with that customer's roles. The trace is the
right material, and it is not something to hand to anyone but the
operator: it names rules, the principals they are written for, whether a
row matched a filter, and other people's roles.

THE OWNER'S DECISION (A7). The "why" answer is administrator-only. Nobody
else may ask it, about anyone, themselves included. object_server's
POST /permissions/why serves it behind the same admin gate as the policy
itself (_permissions_gate_error), and this module only builds the answer.

WHAT IS HERE. ``explain`` is pure: no I/O, no clock beyond the engine's
own, no data directory. The server reads the policy, resolves the person,
reads the row and the schema's fields, and passes them in. The decision is
the engine's -- one call of ``evaluate_permission``, the function
``check_permission`` shares ``_evaluate`` with -- so the explanation cannot
disagree with what the box decides; a mirror computed beside the decision
by a second walk over the rules would drift (object_permissions' trace
note says why). Field outcomes use ``rule_allows_field`` (the one test of a
field against a decision's lists) and
``object_field_permissions.field_access`` (THE schema level), the same
functions every read redaction and write check calls.

WHAT IS DELIBERATELY NOT HERE. Values. The answer names a record's fields
and what happens to each, never what they hold: an administrator can read
the row elsewhere, and a "why" that dumped it would be a second, quieter
way to export records. A deciding rule is shown whole, because it is the
operator's own policy, which they can already read at GET
/permissions/policy. The steps outside the engine that a real request also
meets (the user-object owner rule, an identity that is refused before the
policy is read, the write path's second check of the row as it would be
stored) are not simulated; the server's answer says which of those it
knows about.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

import object_field_permissions
import object_permissions

# What each miss reason of a require rule means for the fence it is.
_REQUIRE_MISS_OUTCOMES = {
    "row_filter_holds": "met",
    "row_filter_needs_record": "waits_for_record",
}

# The actions whose fields have an outcome worth naming.
_READ_ACTIONS = frozenset({object_permissions.READ})
_WRITE_ACTIONS = frozenset({object_permissions.CREATE, object_permissions.UPDATE})


def explain(
    subject: object_permissions.PermissionSubject,
    action: str,
    *,
    policy: object_permissions.PermissionPolicy,
    collection: str,
    record: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    field_names: Iterable[str] = (),
    schema_fields: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The decision for ``subject`` doing ``action`` on ``collection`` (on
    ``record`` when given), and why: the decision, the trace, the rule
    that decided, every rule passed over with its reason, the require
    fences, and each of ``field_names``' outcome. JSON-compatible.

    Raises what the engine raises (a policy naming a combining mode the server does not
    decide raises ValueError, as it does for every caller)."""
    evaluation = object_permissions.evaluate_permission(
        subject, action, policy=policy, collection=collection, record=record, now=now)
    decision, trace = evaluation.decision, evaluation.trace
    assert trace is not None
    trace_payload = object_permissions.trace_to_dict(trace)
    return {
        "decision": object_permissions.decision_to_dict(decision),
        "decided_by": trace.decided_by,
        "rule": _deciding_rule(trace, policy),
        "combining": trace.combining,
        "misses": _misses(trace),
        "require": _require(trace),
        "fields": [
            _field_outcome(name, action.lower(), decision, subject=subject, policy=policy,
                           record=record, field=(schema_fields or {}).get(name))
            for name in field_names
        ],
        "trace": trace_payload,
    }


def _deciding_rule(
    trace: object_permissions.PermissionTrace,
    policy: object_permissions.PermissionPolicy,
) -> dict[str, Any] | None:
    """The rule that decided, by id and position, and as the policy holds
    it; None when a step with no rule decided (an admin role, the access
    mode, the owner fallback)."""
    for step in trace.steps:
        if step.step == trace.decided_by and step.rule_id is not None and step.rule_index is not None:
            rule = policy.rules[step.rule_index]
            return {
                "id": step.rule_id,
                "index": step.rule_index,
                "step": step.step,
                "rule": object_permissions.rule_to_dict(rule),
            }
    return None


def _misses(trace: object_permissions.PermissionTrace) -> list[dict[str, Any]]:
    """Every rule a step consulted and passed over, with the first test it
    failed (object_permissions.MISS_REASONS), in the order the engine met
    them. Rules about other actions or collections are counted by the trace
    (``unrelated``), not listed."""
    return [
        {"step": step.step, "rule_id": miss.rule_id, "rule_index": miss.index, "why": miss.why}
        for step in trace.steps
        for miss in step.misses
    ]


def _require(trace: object_permissions.PermissionTrace) -> dict[str, Any]:
    """The require fences, from the trace's ``require`` step.

    ``consulted`` is False when the engine never reached the step: an
    admin role or a deny decided first, or the policy has no require rule
    (the step is then not in the trace at all). Each fence the step looked
    at is ``refused`` (the one that decided), ``met`` (the row is inside
    it), ``waits_for_record`` (a question with no row: the fence is applied
    to each row later), or ``not_applicable`` with the reason (another
    principal, outside its window)."""
    step = next((s for s in trace.steps if s.step == "require"), None)
    if step is None:
        return {"consulted": False, "outcome": None, "fences": []}
    fences = [
        {
            "rule_id": miss.rule_id,
            "rule_index": miss.index,
            "outcome": _REQUIRE_MISS_OUTCOMES.get(miss.why, "not_applicable"),
            "why": miss.why,
        }
        for miss in step.misses
    ]
    if step.rule_id is not None:
        fences.append({"rule_id": step.rule_id, "rule_index": step.rule_index,
                       "outcome": "refused", "why": "row_filter"})
    return {"consulted": True, "outcome": step.outcome, "fences": fences}


def _rule_lists_outcome(decision: object_permissions.PermissionDecision, name: str) -> str | None:
    """What the decision's rule field lists say about ``name``: ``allowed``,
    ``withheld_by_name`` (a ``denied_fields`` entry), ``not_listed`` (an
    allow-list without it), or None for a refusal (no lists). The verdict is
    rule_allows_field's; the label only says which list gave it."""
    if not decision.allowed:
        return None
    if object_permissions.rule_allows_field(decision, name):
        return "allowed"
    return "withheld_by_name" if name in decision.denied_fields else "not_listed"


def _schema_outcome(
    field: Mapping[str, Any] | None,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """The schema level for this subject, and the entries behind it.

    The level is ``field_access``'s (THE level every read and write uses).
    ``matched`` lists the field's entries whose principal the subject
    matches; ``combined_by`` says how they made the level: under legacy the
    most restrictive, under dron-1 ``hidden`` if any says so, else the
    highest (owner decision A4); ``default`` when none matched; and
    ``unconstrained`` for a field that declares no permissions. None when
    the schema has no such field."""
    if field is None:
        return None
    name = str(field.get("name", ""))
    try:
        level = object_field_permissions.field_access(
            field, subject=subject, policy=policy, record=record)
        entries, default = object_field_permissions._permission_entries(
            field.get("permissions"), field_name=name)
    except ValueError as exc:
        # Every read redaction and write check refuses on this (fail closed).
        return {"level": None, "error": str(exc), "matched": [], "default": None,
                "combined_by": "unreadable", "set_on_create": field.get("set_on_create") is True}
    matched = [
        {"principal": principal, "level": access}
        for principal, access in entries
        if object_permissions.principal_matches(principal, subject, policy, record=record)
    ]
    if not entries and default is None:
        combined_by = "unconstrained"
    elif not matched:
        combined_by = "default"
    elif object_permissions.decides_dron_1(policy):
        combined_by = "dron-1: hidden wins, else the highest"
    else:
        combined_by = "legacy: the most restrictive"
    return {"level": level, "matched": matched, "default": default,
            "combined_by": combined_by, "set_on_create": field.get("set_on_create") is True}


def _field_outcome(
    name: str,
    action: str,
    decision: object_permissions.PermissionDecision,
    *,
    subject: object_permissions.PermissionSubject,
    policy: object_permissions.PermissionPolicy,
    record: Mapping[str, Any] | None,
    field: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """One field: what the rule lists and the schema level say, and for a
    read, create or update the outcome they make together, as the record
    API's redaction (object_access.apply_read_decision) and write check
    (object_field_permissions.denied_write_fields) decide it."""
    rule_lists = _rule_lists_outcome(decision, name)
    schema = _schema_outcome(field, subject=subject, policy=policy, record=record)
    level = schema["level"] if schema is not None else None
    unreadable_schema = schema is not None and "error" in schema
    payload: dict[str, Any] = {"name": name, "rule_lists": rule_lists, "schema": schema}
    if action in _READ_ACTIONS:
        if not decision.allowed:
            payload.update(outcome="refused", because="the row is refused")
        elif rule_lists != "allowed":
            payload.update(outcome="hidden", because=f"rule field lists: {rule_lists}")
        elif unreadable_schema:
            payload.update(outcome="refused", because="the schema's field permissions cannot be read")
        elif level == object_field_permissions.HIDDEN:
            payload.update(outcome="hidden", because="schema level: hidden")
        else:
            payload.update(outcome="shown", because="")
    elif action in _WRITE_ACTIONS:
        dron_1 = object_permissions.decides_dron_1(policy)
        creating = action == object_permissions.CREATE
        if not decision.allowed:
            payload.update(outcome="refused", because="the write is refused")
        elif name == "id":
            payload.update(outcome="may_send", because="id is not judged")
        elif dron_1 and rule_lists != "allowed":
            payload.update(outcome="refused", because=f"dron-1 rule field lists: {rule_lists}")
        elif unreadable_schema:
            payload.update(outcome="refused", because="the schema's field permissions cannot be read")
        elif level in (None, object_field_permissions.EDIT):
            payload.update(outcome="may_send", because="")
        elif (creating and level == object_field_permissions.READ
              and schema is not None and schema["set_on_create"]):
            payload.update(outcome="may_send", because="read, with set_on_create, on a create")
        else:
            payload.update(outcome="refused", because=f"schema level: {level}")
    else:
        payload.update(outcome=None, because=f"fields have no outcome for {action}")
    return payload
