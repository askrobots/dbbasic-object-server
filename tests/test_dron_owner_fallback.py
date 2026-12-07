"""dron-1 has no implicit owner fallback (DRON owner decision A5), and dron-1
is now available (A1).

Under legacy the engine's last step is the owner fallback: with no rule
matching, whoever a row's `owner_id`, `user_id` or `created_by` names may
read, update and delete it, and the owner of a `u_<id>_...` object may do
every owner action on it. 55 of the 57 shipped deny rules existed only to
switch that off. Under dron-1 there is no such step: an owner gets what a
rule grants -- an `owner` rule, or a rule filtered on an owner key -- and
nothing else. Under dron-1 `owner` also names a user object's owner, so a
rule can give back either thing the fallback treated as ownership.

What is pinned here:

- the engine: the fallback grants nothing under dron-1, everywhere it
  reached (rows, user objects), an `owner` rule grants instead, and the
  `owner_fallback` opt-out is inert (there is nothing to switch off);
- the property: on random policies, a dron-1 decision is the legacy
  decision minus exactly the fallback's grants;
- every place the fallback reached, with a stored dron-1 policy:
  object_access, the record API, /api/files and WebDAV, AI chat
  attachments, the object gate (execute, source, state, logs, files,
  versions, share), and the why route's explanation;
- the switch: saving dron-1 is held until the operator confirms the report
  of what owners lose, per collection and action, measured on the rows;
  a restore that switches names the same losses.

Legacy is unchanged: tests/test_permission_trace.py holds it to the frozen
engine, and every reach test below runs its legacy control too.
"""

from __future__ import annotations

import dataclasses
import io
import json
import random
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest

import object_access
import object_permission_store
import object_permissions as permissions
import object_policy_diff
import object_records
import object_server
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ai_attachment_policy as attachments  # noqa: E402
import test_user_file_surfaces_agree as surfaces  # noqa: E402
from test_object_server import request  # noqa: E402
from test_owner_rule_collection_level import make_box  # noqa: E402
from test_permission_why import box as why_box  # noqa: E402,F401  (a fixture)
from test_permission_why import why  # noqa: E402

DRON_1 = permissions.COMBINING_DRON_1
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
SEVEN = PermissionSubject(user_id="7")
EIGHT = PermissionSubject(user_id="8")
MINE = {"id": "r1", "owner_id": "7", "status": "open"}
RECORD_ACTIONS = ("read", "update", "delete")


def _policy(*rules, combining=DRON_1, access_mode="role_based"):
    return PermissionPolicy(access_mode=access_mode, rules=tuple(rules), combining=combining)


def _ask(subject, action, policy, **where):
    return permissions.check_permission(subject, action, policy=policy, now=NOW, **where)


def _store(data_dir, payload):
    """Write a policy file as an operator's editor would (a stored dron-1
    file loads; a save through the store asks for the confirmed report)."""
    path = object_permission_store.policy_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    object_permission_store._POLICY_CACHE.clear()


# =============================================================================
# The engine
# =============================================================================

@pytest.mark.parametrize("key", permissions.OWNER_KEYS)
@pytest.mark.parametrize("action", RECORD_ACTIONS)
def test_an_owner_gets_nothing_from_the_fallback_under_dron_1(key, action):
    row = {"id": "r1", key: "7"}
    assert _ask(SEVEN, action, _policy(combining=None), collection="runs", record=row).reason == "record owner"
    decision = _ask(SEVEN, action, _policy(), collection="runs", record=row)
    assert not decision.allowed
    assert (decision.code, decision.http_status) == ("forbidden", 403)
    assert decision.reason == "no matching role rule for " + action + " on collection runs"


@pytest.mark.parametrize("rule", [
    PermissionRule.allow("owner", RECORD_ACTIONS, collection="runs", reason="own runs"),
    PermissionRule.allow("registered", RECORD_ACTIONS, collection="runs",
                         row_filter={"owner_id": "$user_id"}, reason="own runs"),
], ids=["owner rule", "owner-key filter"])
def test_a_rule_gives_the_owner_what_the_fallback_used_to(rule):
    for action in RECORD_ACTIONS:
        assert _ask(SEVEN, action, _policy(rule), collection="runs", record=MINE).reason == "own runs"
        assert not _ask(EIGHT, action, _policy(rule), collection="runs", record=MINE).allowed


def test_an_owner_rule_grants_only_its_actions_and_its_collection():
    rule = PermissionRule.allow("owner", ["read"], collection="runs")
    assert _ask(SEVEN, "read", _policy(rule), collection="runs", record=MINE).allowed
    assert not _ask(SEVEN, "update", _policy(rule), collection="runs", record=MINE).allowed
    assert not _ask(SEVEN, "read", _policy(rule), collection="notes", record=MINE).allowed


def test_the_owner_fallback_opt_out_is_inert_under_dron_1():
    """Nothing to switch off: the owner is refused with or without it, and
    an explicit grant beside it still grants, as under legacy."""
    opt_out = PermissionRule.deny(permissions.OWNER_FALLBACK, ["update"], collection="runs", reason="off")
    grant = PermissionRule.allow("owner", ["update"], collection="runs", reason="own runs")
    without = _ask(SEVEN, "update", _policy(), collection="runs", record=MINE)
    assert _ask(SEVEN, "update", _policy(opt_out), collection="runs", record=MINE) == without
    assert _ask(SEVEN, "update", _policy(opt_out, grant), collection="runs", record=MINE).reason == "own runs"
    # Under legacy the opt-out is what refuses, with its reason.
    assert _ask(SEVEN, "update", _policy(opt_out, combining=None), collection="runs",
                record=MINE).reason == "off"


@pytest.mark.parametrize("action", sorted(permissions.OWNER_ACTIONS))
def test_a_user_object_is_not_its_owners_without_a_rule_under_dron_1(action):
    assert _ask(SEVEN, action, _policy(combining=None), object_id="u_7_report").reason == "object owner"
    assert not _ask(SEVEN, action, _policy(), object_id="u_7_report").allowed


def test_an_owner_rule_naming_no_resource_gives_a_user_object_back_to_its_owner_only():
    mine = PermissionRule.allow("owner", ["read", "execute", "source"], reason="my objects")
    for action in ("read", "execute", "source"):
        assert _ask(SEVEN, action, _policy(mine), object_id="u_7_report").reason == "my objects"
        assert not _ask(EIGHT, action, _policy(mine), object_id="u_7_report").allowed
    assert not _ask(SEVEN, "update", _policy(mine), object_id="u_7_report").allowed
    assert not _ask(SEVEN, "read", _policy(mine), object_id="tools_cli").allowed  # not a user object
    # Under legacy `owner` keeps meaning a row only: the fallback, not the
    # rule, decides the object, and a deny for `owner` does not reach it.
    assert _ask(SEVEN, "read", _policy(mine, combining=None), object_id="u_7_report").reason == "object owner"
    deny = PermissionRule.deny("owner", ["execute"], reason="no running")
    assert _ask(SEVEN, "execute", _policy(deny, combining=None), object_id="u_7_report").allowed
    assert _ask(SEVEN, "execute", _policy(deny, mine), object_id="u_7_report").reason == "no running"


OBJECT_ACTIONS = ("execute", "source", "state", "logs", "files", "versions", "share")


def test_an_owner_rule_for_the_object_actions_gives_objects_back_and_no_rows():
    """What docs/permissions-model.md recommends for user objects: those
    actions are asked only about objects, so the rule opens no row. (With
    read, update or delete in it, a rule naming no resource would cover
    every collection's rows too: the fallback back, without its opt-outs.)"""
    objects_only = PermissionRule.allow("owner", OBJECT_ACTIONS)
    for action in OBJECT_ACTIONS:
        assert _ask(SEVEN, action, _policy(objects_only), object_id="u_7_report").allowed
    for action in RECORD_ACTIONS:
        assert not _ask(SEVEN, action, _policy(objects_only), collection="runs", record=MINE).allowed
    too_wide = PermissionRule.allow("owner", ["read"])
    assert _ask(SEVEN, "read", _policy(too_wide), collection="runs", record=MINE).allowed


def test_private_access_mode_is_the_operators_declaration_not_the_fallback():
    """`private` says "objects are their owners'" out loud, so it is not
    the implicit fallback A5 removes: unchanged under dron-1."""
    for combining in (None, DRON_1):
        policy = _policy(combining=combining, access_mode="private")
        assert _ask(SEVEN, "execute", policy, object_id="u_7_report").reason == "object owner"
        assert not _ask(EIGHT, "execute", policy, object_id="u_7_report").allowed


def test_an_admin_and_the_access_mode_still_decide_first():
    admin = PermissionSubject(user_id="1", roles=("admin",))
    assert _ask(admin, "delete", _policy(), collection="runs", record=MINE).reason == "admin role"
    assert _ask(SEVEN, "read", _policy(access_mode="public"), collection="runs", record=MINE).allowed


def test_the_trace_says_the_fallback_was_not_consulted_and_what_legacy_would_have_done():
    evaluation = permissions.evaluate_permission(SEVEN, "update", policy=_policy(), collection="runs",
                                                 record=MINE, now=NOW)
    assert evaluation.trace.decided_by == "access_mode"
    assert evaluation.trace.combining == DRON_1
    step = next(s for s in evaluation.trace.steps if s.step == "owner_fallback")
    assert step.outcome == "passed"
    assert step.detail == ("dron-1: no implicit owner fallback; legacy would have allowed it "
                           "(record owner), and no rule here grants it")
    other = permissions.evaluate_permission(EIGHT, "update", policy=_policy(), collection="runs",
                                            record=MINE, now=NOW)
    assert next(s for s in other.trace.steps if s.step == "owner_fallback").detail == (
        "dron-1: no implicit owner fallback")
    assert "7" not in json.dumps(permissions.trace_to_dict(evaluation.trace)), "no record data"


# =============================================================================
# The property: dron-1 is legacy minus exactly the fallback's grants
# =============================================================================

POOL = ["u1", "u2", "acme", "open", ""]
FIELDS = ["owner_id", "user_id", "created_by", "status", "account_id"]


def _random_rule(rng):
    effect = rng.choice(["allow", "allow", "allow", "deny", "require"])
    principal = rng.choice(["public", "registered", "owner", "owner", "role:a", "user:u1", "account:acme"]
                           + (["owner_fallback"] if effect == "deny" else []))
    if effect == "require" and principal == "owner_fallback":
        principal = "owner"
    row_filter = {}
    for field in rng.sample(FIELDS, rng.choice([0, 0, 1, 2])):
        row_filter[field] = rng.choice(POOL + ["$user_id", "$account_id"])
    if effect == "require" and not row_filter:
        row_filter = {"status": "open"}
    collection = rng.choice([None, "notes", "notes", "tasks"])
    if effect == "require" and collection is None:
        collection = "notes"
    return PermissionRule(
        effect=effect,
        actions=frozenset({"*"}) if rng.random() < 0.1 else frozenset(rng.sample(
            ["read", "update", "delete", "create", "execute", "source"], rng.randint(1, 3))),
        principal=principal,
        collection=collection,
        object_id=None if effect == "require" or rng.random() < 0.85 else rng.choice(["u_1_x", "obj1"]),
        row_filter=row_filter,
        fields=frozenset(rng.sample(FIELDS, 2)) if effect == "allow" and rng.random() < 0.2 else None,
        reason=rng.choice(["", "r"]),
    )


def _as_object_owner_rules(policy, object_id):
    """The reference's one adjustment: under dron-1 `owner` also names the
    owner of the user object asked about, which a legacy policy says with
    `user:<id>`. Applied only to a question about a user object with no
    record (the property's only object questions)."""
    parsed = permissions.parse_user_object_id(object_id) if object_id else None
    if parsed is None:
        return policy
    return dataclasses.replace(policy, rules=tuple(
        dataclasses.replace(rule, principal=f"user:{parsed[0]}",
                            reason=rule.reason or ("owner rule" if rule.effect == "allow" else ""))
        if rule.principal == "owner" else rule
        for rule in policy.rules))


def _as_deferred_filtered_owner_rules(policy, action, collection, object_id, record):
    """The reference's second adjustment: asked about a collection with no
    record and no object, for anything but create, dron-1 lets a
    row-filtered `owner` allow through to the per-row check, as a filtered
    rule for `registered` is (legacy lets only an unfiltered one through:
    with the fallback, a filtered one would grant what its filter leaves
    out; security review of A5, MED-1)."""
    if record is not None or object_id is not None or collection is None or action == "create":
        return policy
    return dataclasses.replace(policy, rules=tuple(
        dataclasses.replace(rule, principal="registered", reason=rule.reason or "owner rule")
        if rule.effect == "allow" and rule.principal == "owner" and rule.row_filter else rule
        for rule in policy.rules))


def _deciding_index(trace):
    return next((step.rule_index for step in trace.steps if step.step == trace.decided_by
                 and step.outcome != "passed"), None)


def test_dron_1_decides_as_legacy_minus_exactly_the_fallback_grants():
    """For every question: when legacy's last step (the owner fallback)
    granted, dron-1 refuses with the access mode's refusal; otherwise dron-1
    decides as legacy does -- allowed or not, the same deciding step and
    rule, reason, code, status and row filter. (Field lists differ by A3,
    which tests/test_dron_field_combining.py holds to its own reference.)"""
    rng = random.Random(20261206)
    cases = granted_by_fallback = 0
    for _ in range(500):
        rules = tuple(_random_rule(rng) for _ in range(rng.randint(0, 7)))
        mode = rng.choice(["role_based", "role_based", "private", "public", "registered"])
        legacy = PermissionPolicy(access_mode=mode, rules=rules, user_roles={"u2": ("a",)})
        dron = dataclasses.replace(legacy, combining=DRON_1)
        for _ in range(30):
            subject = PermissionSubject(user_id=rng.choice([None, "u1", "u2", "1"]),
                                        account_id=rng.choice([None, "acme"]))
            action = rng.choice(["read", "update", "delete", "create", "execute", "source"])
            collection, object_id, record = rng.choice([
                ("notes", None, "row"), ("notes", None, "row"), ("tasks", None, "row"),
                ("notes", None, None), (None, "u_1_x", None), (None, "obj1", None)])
            if record == "row":
                record = {f: rng.choice(POOL) for f in rng.sample(FIELDS, rng.randint(0, len(FIELDS)))}
            where = dict(collection=collection, object_id=object_id, record=record, now=NOW)
            reference = permissions.evaluate_permission(
                subject, action, policy=_as_deferred_filtered_owner_rules(
                    _as_object_owner_rules(legacy, object_id), action, collection, object_id, record),
                **where)
            got = permissions.evaluate_permission(subject, action, policy=dron, **where)
            cases += 1
            if reference.trace.decided_by == "owner_fallback" and reference.decision.allowed:
                granted_by_fallback += 1
                assert not got.decision.allowed
                assert got.trace.decided_by == "access_mode"
                mode_refusal = permissions._access_mode_decision(
                    subject, mode, action, collection=collection, object_id=object_id)
                assert got.decision == mode_refusal
                continue
            if reference.trace.decided_by == "owner_fallback":
                # legacy refused through an opt-out: dron-1 refuses too, as the mode does
                assert not got.decision.allowed and got.trace.decided_by == "access_mode"
                continue
            expected, decision = reference.decision, got.decision
            assert (decision.allowed, decision.reason, decision.code, decision.http_status,
                    dict(decision.row_filter)) == (expected.allowed, expected.reason, expected.code,
                                                   expected.http_status, dict(expected.row_filter))
            # The same step and the same rule, by position (an adjusted
            # reference rule has another id).
            assert (got.trace.decided_by, _deciding_index(got.trace)) == (
                reference.trace.decided_by, _deciding_index(reference.trace))
    assert cases == 15000 and granted_by_fallback > 300, (cases, granted_by_fallback)


# =============================================================================
# Every place the fallback reached, with a stored dron-1 policy
# =============================================================================

NOTES_POLICY = {
    "access_mode": "role_based",
    "rules": [
        # Lets every signed-in user past the record API's collection-level
        # question for update and delete -- the shape under which the
        # fallback reached the API (docs/permissions-model.md, "The
        # fallback applies after your rules").
        {"effect": "allow", "principal": "registered", "actions": ["read", "update", "delete"],
         "collection": "notes", "row_filter": {"content": "shared"}, "reason": "shared notes"},
    ],
}
OWN_NOTES_RULE = {"effect": "allow", "principal": "owner", "actions": ["read", "update", "delete"],
                  "collection": "notes", "reason": "a person keeps their own notes"}


@pytest.fixture(params=["legacy", DRON_1, "dron-1 with an owner rule"])
def notes_box(request, tmp_path, monkeypatch):
    data, headers = make_box(tmp_path, monkeypatch, NOTES_POLICY)
    if request.param != "legacy":
        rules = NOTES_POLICY["rules"] + ([OWN_NOTES_RULE] if "owner rule" in request.param else [])
        _store(data, {**NOTES_POLICY, "rules": rules, "combining": DRON_1})
    return request.param, data, headers


def test_object_access(notes_box):
    mode, data, _headers = notes_box
    note = {"id": "n1", "content": "ann's", "owner_id": "ann"}
    ann = object_access.Access({"user_id": "ann"}, base_dir=data)
    expected = mode != DRON_1
    for action in RECORD_ACTIONS:
        assert ann.can(action, "notes", note) is expected, (mode, action)
    assert (ann.get("notes", "n1") is not None) is expected
    assert not object_access.Access({"user_id": "bob"}, base_dir=data).can("update", "notes", note)


def test_the_record_api(notes_box):
    mode, data, headers = notes_box
    expected = 200 if mode != DRON_1 else 404
    status, _, body = request("/collections/notes/records/n1", headers=headers["ann"])
    assert status == expected, body
    status, _, body = request("/collections/notes/records/n1", method="PUT",
                              body=json.dumps({"content": "edited"}).encode(), headers=headers["ann"])
    assert (status == 200) is (mode != DRON_1), body
    status, _, body = request("/collections/notes/records", headers=headers["ann"])
    assert status == 200 and [r["id"] for r in body["records"]] == (["n1"] if mode != DRON_1 else [])
    status, _, _body = request("/collections/notes/records/n1", method="DELETE", headers=headers["ann"])
    assert (status == 200) is (mode != DRON_1)


FILES_RULES = [{"effect": "allow", "principal": "registered", "actions": ["read", "delete"],
                "collection": "files", "row_filter": {"is_public": "true"}, "reason": "public files"}]
OWN_FILES_RULE = {"effect": "allow", "principal": "owner", "actions": ["read", "delete"],
                  "collection": "files", "reason": "a person keeps their own files"}


def _files_policy(mode):
    rules = FILES_RULES + ([OWN_FILES_RULE] if "owner rule" in mode else [])
    return {"access_mode": "role_based", "rules": rules, "user_roles": surfaces.USER_ROLES,
            **({"combining": DRON_1} if mode != "legacy" else {})}


@pytest.mark.parametrize("verb", ["list", "get", "delete"])
@pytest.mark.parametrize("mode", ["legacy", DRON_1, "dron-1 with an owner rule"])
def test_api_files_and_webdav(tmp_path, monkeypatch, mode, verb):
    data_dir, ids = surfaces._box(tmp_path, monkeypatch, "enforced", "allow_read", surfaces.OWNER)
    _store(data_dir, _files_policy(mode))
    token = surfaces._key(data_dir, surfaces.OWNER)
    json_answer = surfaces._json(verb, token, ids["a.txt"], surfaces.OWNER)
    dav_answer = surfaces._webdav(verb, token, "b.txt")
    expected = "ok" if mode != DRON_1 else ("hidden", "refused")
    if mode == DRON_1:
        assert json_answer in expected and dav_answer in expected, (json_answer, dav_answer)
    else:
        assert (json_answer, dav_answer) == ("ok", "ok")


@pytest.mark.parametrize("mode", ["legacy", DRON_1, "dron-1 with an owner rule"])
def test_ai_chat_attachments(tmp_path, monkeypatch, mode):
    data_dir, headers = attachments._box(tmp_path, monkeypatch, "enforced", "allow_read",
                                         attachments.OWNER, attachments.OWNER)
    _store(data_dir, _files_policy(mode))
    status, payload, calls = attachments._attach(monkeypatch, headers, ["f1"])
    if mode == DRON_1:
        assert status == 400 and not calls, payload
    else:
        assert status == 200 and len(calls) == 1, payload


@pytest.mark.parametrize("action", sorted(permissions.OWNER_ACTIONS))
def test_the_object_gate_for_every_owner_action(action):
    """execute, source, state, logs, files, versions, share (and read,
    update, delete) on a user object: every object route asks this gate
    (_send_permission_denied_if_needed -> _object_permission_decision)."""
    def gate(policy):
        return object_server._object_permission_decision(SEVEN, action, policy, "u_7_report")

    assert gate(_policy(combining=None)).allowed
    assert not gate(_policy()).allowed
    mine = PermissionRule.allow("owner", sorted(permissions.OWNER_ACTIONS), reason="my objects")
    assert gate(_policy(mine)).allowed
    assert not object_server._object_permission_decision(EIGHT, action, _policy(mine), "u_7_report").allowed


def test_the_why_route_explains_a_dron_1_refusal(why_box):
    """alice owns notes/n1 and no rule names notes: legacy lets her delete
    it through the fallback, dron-1 does not, and the why answer is the
    box's decision and says so."""
    body = {"user": "alice", "action": "delete", "collection": "notes", "id": "n1"}
    status, legacy = why(body)
    assert status == 200 and legacy["decision"]["allowed"] and legacy["decided_by"] == "owner_fallback"
    stored = json.loads(object_permission_store.policy_path(why_box).read_text())
    _store(why_box, {**stored, "combining": DRON_1})
    status, answer = why(body)
    assert status == 200, answer
    assert answer["combining"] == DRON_1
    assert answer["decision"]["allowed"] is False and answer["decided_by"] == "access_mode"
    step = next(s for s in answer["trace"]["steps"] if s["step"] == "owner_fallback")
    assert "legacy would have allowed it (record owner)" in step["detail"]
    _store(why_box, {**stored, "combining": DRON_1, "rules": stored["rules"] + [
        {"effect": "allow", "principal": "owner", "actions": ["delete"], "collection": "notes",
         "reason": "people delete their own notes"}]})
    status, answer = why(body)
    assert answer["decision"]["allowed"] and answer["decided_by"] == "allow"
    assert answer["rule"]["rule"]["principal"] == "owner"


# =============================================================================
# Switching: the report the operator confirms
# =============================================================================

def _notes_box(tmp_path, monkeypatch):
    return make_box(tmp_path, monkeypatch, NOTES_POLICY)


def test_the_switch_report_names_what_each_owner_loses_per_collection_and_action(tmp_path, monkeypatch):
    data, _headers = _notes_box(tmp_path, monkeypatch)
    incoming = {**NOTES_POLICY, "combining": DRON_1}
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as held:
        object_permission_store.replace_policy(incoming, data)
    report = held.value.report
    assert (report["from"], report["to"], report["owner_fallback"]) == ("legacy", DRON_1, "removed")
    # ann and bob each own one note that no rule grants them: read, update
    # and delete came from the fallback alone.
    assert report["losses"] == [{"collection": "notes", "action": action, "rows": 2, "owners": 2}
                                for action in RECORD_ACTIONS]
    assert report["suggested_rules"] == [{
        "effect": "allow", "principal": "owner", "actions": list(RECORD_ACTIONS), "collection": "notes",
        "reason": "owners keep what the legacy owner fallback gave them on their own rows"}]
    assert report["truncated"] == [] and "over-counted, never missed" in report["judged_with"]
    assert "notes: update lost on 2 row(s) of 2 owner(s)" in str(held.value)
    assert json.loads(object_permission_store.policy_path(data).read_text()).get("combining") is None


def test_an_owner_rule_in_the_incoming_policy_means_nothing_is_lost(tmp_path, monkeypatch):
    data, _headers = _notes_box(tmp_path, monkeypatch)
    incoming = {**NOTES_POLICY, "rules": NOTES_POLICY["rules"] + [OWN_NOTES_RULE], "combining": DRON_1}
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as held:
        object_permission_store.replace_policy(incoming, data)
    assert held.value.report["losses"] == [] and held.value.report["suggested_rules"] == []
    object_permission_store.replace_policy(incoming, data, confirm_combining=held.value.report_hash)
    assert object_permission_store.load_policy(data).combining == DRON_1


def test_the_confirmation_is_bound_to_the_rows_it_was_measured_on(tmp_path, monkeypatch):
    """A hash from before another owned row arrived no longer confirms."""
    data, headers = _notes_box(tmp_path, monkeypatch)
    incoming = {**NOTES_POLICY, "combining": DRON_1}
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as first:
        object_permission_store.replace_policy(incoming, data)
    with open(data / "collections" / "notes" / "records.tsv", "a") as handle:
        handle.write("n3\tcat's\tcat\n")
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as second:
        object_permission_store.replace_policy(incoming, data, confirm_combining=first.value.report_hash)
    assert second.value.report["losses"][0]["rows"] == 3
    object_permission_store.replace_policy(incoming, data, confirm_combining=second.value.report_hash)


def test_the_confirmation_is_bound_to_the_policy_it_was_shown_for(tmp_path):
    """Security review of A5, LOW-2 (the reviewer's hash_replay): an empty
    box gives policy A and policy B the same report, so A's hash used to
    save B -- another access mode and a rule nobody was shown. The hash
    binds the policy as it will be saved."""
    a = {"access_mode": "role_based", "combining": DRON_1, "rules": []}
    b = {"access_mode": "public", "combining": DRON_1, "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "notes",
         "reason": "x"}]}
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as shown_a:
        object_permission_store.replace_policy(a, tmp_path)
    with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as shown_b:
        object_permission_store.replace_policy(b, tmp_path, confirm_combining=shown_a.value.report_hash)
    assert shown_a.value.report == shown_b.value.report  # the reports alone cannot tell them apart
    assert shown_a.value.report_hash != shown_b.value.report_hash
    assert not object_permission_store.policy_path(tmp_path).exists()
    saved = object_permission_store.replace_policy(b, tmp_path, confirm_combining=shown_b.value.report_hash)
    assert (saved.access_mode, saved.combining, len(saved.rules)) == ("public", DRON_1, 1)


def test_a_collection_bigger_than_the_limit_is_read_up_to_it_and_says_so(tmp_path, monkeypatch):
    """Only the rows up to the limit are copied and judged (LOW-3), not the
    whole collection sliced afterwards."""
    data, _headers = _notes_box(tmp_path, monkeypatch)
    policy = permissions.policy_from_dict({**NOTES_POLICY, "combining": DRON_1})
    judged = []
    real = permissions.check_permission

    def counting(subject, action, **kwargs):
        judged.append(kwargs.get("record", {}).get("id"))
        return real(subject, action, **kwargs)

    monkeypatch.setattr(permissions, "check_permission", counting)
    losses = object_policy_diff.owner_fallback_losses(policy, data, row_limit=1)
    assert losses["truncated"] == ["notes"] and losses["losses"][0]["rows"] == 1
    assert set(judged) == {"n1"}
    rows, more = object_records.read_collection_records_head("notes", 1, base_dir=data)
    assert [row["id"] for row in rows] == ["n1"] and more
    rows, more = object_records.read_collection_records_head("notes", 5, base_dir=data)
    assert [row["id"] for row in rows] == ["n1", "n2"] and not more


def test_the_report_says_owners_keep_their_objects_under_private_access_mode(tmp_path, monkeypatch):
    """LOW-4: under access_mode private the mode, not the fallback, gives an
    owner their u_ objects, so the report must not say they lose them."""
    data, _headers = _notes_box(tmp_path, monkeypatch)
    for mode, says in (("private", "owners keep them"), ("role_based", "lose the fallback's grant")):
        with pytest.raises(object_permission_store.CombiningSwitchUnconfirmed) as held:
            object_permission_store.replace_policy({**NOTES_POLICY, "access_mode": mode, "combining": DRON_1}, data)
        assert says in held.value.report["judged_with"], mode
    seven = PermissionSubject(user_id="7")
    private = PermissionPolicy(access_mode="private", combining=DRON_1)
    assert permissions.check_permission(seven, "execute", policy=private, object_id="u_7_report").allowed


def test_a_restore_that_switches_to_dron_1_names_the_same_losses(tmp_path, monkeypatch):
    data, _headers = _notes_box(tmp_path, monkeypatch)
    archive = tmp_path / "backup.tar.gz"
    payload = json.dumps({**NOTES_POLICY, "combining": DRON_1}).encode()
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo(object_policy_diff.POLICY_MEMBER)
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))
    diff = object_policy_diff.restore_policy_diff(archive, data, select=[object_policy_diff.POLICY_MEMBER])
    [change] = [c for c in diff["changes"] if c["kind"] == "combining"]
    assert change["effect"] == "loosens" and "owner fallback is removed" in change["text"]
    assert [(loss["collection"], loss["action"]) for loss in change["owners_lose"]["losses"]] == [
        ("notes", action) for action in RECORD_ACTIONS]
