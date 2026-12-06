"""dron-1's field half: rule field lists combine by union (owner decision
A3), schema field levels take the highest unless one says hidden (A4).

Under legacy the FIRST matching allow's `fields`/`denied_fields` are the
decision's, so what a person sees depends on rule order and on which of
their roles' rules is listed first; and a schema field's level is the most
restrictive of the subject's matching principals, so holding one more role
can take edit away. dron-1 fixes both. The design, with the cases the
decision text was silent on (a deny-list vetoes; `default` is not one more
matching level; write decisions bound the keys a write sends), is
docs/permissions-model.md, "dron-1: field lists and field levels".

dron-1 as a whole is not built (A5, no implicit owner fallback, is still to
come), so it stays refused at save and unreadable on disk. These tests
decide it through the engine's test-only switch,
`object_permissions._COMBINING_PREVIEW`, on policies built in code; the
guard tests at the end prove the switch reaches neither a save nor a file.
"""

from __future__ import annotations

import dataclasses
import json
import random
import sys
from pathlib import Path

import pytest

import object_field_permissions
import object_permission_store
import object_permissions
import object_server
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject
from scripts.try_package import Sandbox

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_object_server import (  # noqa: E402
    enable_admin_token,
    request,
    save_permission_policy,
    write_records,
)

ROOT = Path(__file__).resolve().parents[1]
DRON_1 = object_permissions.COMBINING_DRON_1


@pytest.fixture
def dron1(monkeypatch):
    """Let the engine decide a dron-1 policy built in code."""
    monkeypatch.setattr(object_permissions, "_COMBINING_PREVIEW", frozenset({DRON_1}))


def _policy(*rules, combining=DRON_1, access_mode="role_based"):
    return PermissionPolicy(access_mode=access_mode, rules=tuple(rules), combining=combining)


def _read(policy, subject, *, record=None, action="read", collection="tickets"):
    return object_permissions.check_permission(subject, action, policy=policy,
                                               collection=collection, record=record)


def _visible(decision, record):
    assert decision.allowed, decision.reason
    return set(object_permissions.apply_rule_field_lists(record, decision))


SUPPORT = PermissionSubject(user_id="sam", roles=("support",))
ROW = {"id": "t1", "owner_id": "olga", "title": "T", "status": "open", "notes": "N", "cost": "9"}

EVERYONE_TITLE = PermissionRule.allow("registered", ["read"], collection="tickets", fields=["id", "title"])
SUPPORT_NOTES = PermissionRule.allow("role:support", ["read"], collection="tickets",
                                     fields=["id", "status", "notes"])


# --- A3: union ------------------------------------------------------------------------

def test_dron_1_unions_the_allow_lists_of_every_rule_that_grants_the_read(dron1):
    """The hole the review found: a support agent is also signed in, matched
    the `registered` rule first and never saw the notes their own role's
    rule lists. Union: both lists."""
    for record in (ROW, None):
        decision = _read(_policy(EVERYONE_TITLE, SUPPORT_NOTES), SUPPORT, record=record)
        assert decision.fields == frozenset({"id", "title", "status", "notes"})
        assert decision.denied_fields == frozenset()
    assert _visible(_read(_policy(EVERYONE_TITLE, SUPPORT_NOTES), SUPPORT, record=ROW), ROW) == {
        "id", "title", "status", "notes"}


def test_under_dron_1_the_order_of_the_rules_does_not_change_the_fields(dron1):
    forward = _read(_policy(EVERYONE_TITLE, SUPPORT_NOTES), SUPPORT, record=ROW)
    backward = _read(_policy(SUPPORT_NOTES, EVERYONE_TITLE), SUPPORT, record=ROW)
    assert forward.fields == backward.fields
    # ...while the deciding rule, and so the reason, is still the first.
    assert forward.reason != backward.reason or EVERYONE_TITLE.reason == SUPPORT_NOTES.reason


def test_a_granting_rule_with_no_field_list_grants_every_field(dron1):
    whole = PermissionRule.allow("role:support", ["read"], collection="tickets")
    decision = _read(_policy(EVERYONE_TITLE, whole), SUPPORT, record=ROW)
    assert decision.fields is None
    assert _visible(decision, ROW) == set(ROW)


def test_rules_that_do_not_grant_this_question_add_no_fields(dron1):
    """Only rules that grant the action here take part: another action,
    another collection, another principal, a row filter the row fails, a
    closed window."""
    others = (
        PermissionRule.allow("role:support", ["update"], collection="tickets", fields=["cost"]),
        PermissionRule.allow("role:support", ["read"], collection="other", fields=["cost"]),
        PermissionRule.allow("role:auditor", ["read"], collection="tickets", fields=["cost"]),
        PermissionRule.allow("role:support", ["read"], collection="tickets", fields=["cost"],
                             row_filter={"status": "closed"}),
        PermissionRule.allow("role:support", ["read"], collection="tickets", fields=["cost"],
                             expires_at="2000-01-01T00:00:00Z"),
    )
    decision = _read(_policy(EVERYONE_TITLE, *others), SUPPORT, record=ROW)
    assert decision.fields == frozenset({"id", "title"})


def test_read_and_update_fields_are_each_their_own_actions_union(dron1):
    policy = _policy(
        EVERYONE_TITLE, SUPPORT_NOTES,
        PermissionRule.allow("registered", ["update"], collection="tickets", fields=["title"]),
        PermissionRule.allow("role:support", ["update"], collection="tickets", fields=["status"]),
    )
    assert _read(policy, SUPPORT, record=ROW).fields == frozenset({"id", "title", "status", "notes"})
    assert _read(policy, SUPPORT, record=ROW, action="update").fields == frozenset({"title", "status"})


def test_require_rules_do_not_touch_the_fields_of_a_row_they_let_through(dron1):
    fence = PermissionRule.require("registered", ["read"], collection="tickets",
                                   row_filter={"status": "open"})
    without = _read(_policy(EVERYONE_TITLE, SUPPORT_NOTES), SUPPORT, record=ROW)
    with_fence = _read(_policy(EVERYONE_TITLE, fence, SUPPORT_NOTES), SUPPORT, record=ROW)
    assert (with_fence.fields, with_fence.denied_fields) == (without.fields, without.denied_fields)
    assert not _read(_policy(EVERYONE_TITLE, fence, SUPPORT_NOTES), SUPPORT,
                     record={**ROW, "status": "closed"}).allowed


def test_admin_access_mode_and_owner_fallback_still_grant_every_field(dron1):
    admin = PermissionSubject(user_id="ada", roles=("admin",))
    assert _read(_policy(EVERYONE_TITLE), admin, record=ROW).fields is None
    assert _read(_policy(EVERYONE_TITLE, access_mode="public"), SUPPORT, record=ROW).fields is None
    # A5 is not built: the owner fallback still grants when no rule does.
    owner = PermissionSubject(user_id="olga")
    decision = _read(_policy(SUPPORT_NOTES), owner, record=ROW)
    assert decision.allowed and decision.fields is None


# --- A3: a deny-list against an allow-list ----------------------------------------------

NO_NOTES = PermissionRule.allow("registered", ["read"], collection="tickets", denied_fields=["notes"])
SUPPORT_WITH_NOTES = PermissionRule.allow("role:support", ["read"], collection="tickets",
                                          fields=["id", "title", "notes"])


@pytest.mark.parametrize("rules", [(NO_NOTES, SUPPORT_WITH_NOTES), (SUPPORT_WITH_NOTES, NO_NOTES)],
                         ids=["deny-list first", "allow-list first"])
def test_a_deny_list_on_one_granting_rule_vetoes_an_allow_list_on_another(dron1, rules):
    """The decision is silent on deny-lists; read as less access: a field a
    granting rule withholds by name stays withheld, whatever the order."""
    decision = _read(_policy(*rules), SUPPORT, record=ROW)
    assert decision.fields is None and decision.denied_fields == frozenset({"notes"})
    assert _visible(decision, ROW) == set(ROW) - {"notes"}


def test_legacy_lets_the_order_decide_the_same_pair():
    first = _read(_policy(NO_NOTES, SUPPORT_WITH_NOTES, combining=None), SUPPORT, record=ROW)
    second = _read(_policy(SUPPORT_WITH_NOTES, NO_NOTES, combining=None), SUPPORT, record=ROW)
    assert _visible(first, ROW) == set(ROW) - {"notes"}
    assert _visible(second, ROW) == {"id", "title", "notes"}


def test_deny_lists_union_and_a_rules_own_deny_list_applies_to_its_own_list(dron1):
    a = PermissionRule.allow("registered", ["read"], collection="tickets",
                             fields=["id", "title", "cost"], denied_fields=["cost"])
    b = PermissionRule.allow("role:support", ["read"], collection="tickets", denied_fields=["status"])
    decision = _read(_policy(a, b), SUPPORT, record=ROW)
    assert decision.fields is None and decision.denied_fields == frozenset({"cost", "status"})
    assert _visible(decision, ROW) == {"id", "owner_id", "title", "notes"}


# --- the trace ------------------------------------------------------------------------

def test_the_trace_names_every_rule_whose_lists_were_combined(dron1):
    policy = _policy(EVERYONE_TITLE, SUPPORT_NOTES)
    evaluation = object_permissions.evaluate_permission(SUPPORT, "read", policy=policy,
                                                        collection="tickets", record=ROW)
    trace = evaluation.trace
    assert trace.combining == DRON_1
    assert trace.rule_id == object_permissions.rule_id(EVERYONE_TITLE)
    assert trace.field_rules == (object_permissions.rule_id(EVERYONE_TITLE),
                                 object_permissions.rule_id(SUPPORT_NOTES))
    assert trace.fields == ("id", "notes", "status", "title")
    allow_step = next(step for step in trace.steps if step.step == "allow")
    assert "field lists of 2 granting rules combined" in allow_step.detail
    payload = object_permissions.trace_to_dict(trace)
    assert payload["field_rules"] == list(trace.field_rules)


def test_a_legacy_trace_has_no_field_rules_key():
    policy = _policy(EVERYONE_TITLE, SUPPORT_NOTES, combining=None)
    trace = object_permissions.evaluate_permission(SUPPORT, "read", policy=policy,
                                                   collection="tickets", record=ROW).trace
    assert trace.field_rules == ()
    assert "field_rules" not in object_permissions.trace_to_dict(trace)
    assert trace.fields == ("id", "title")


# --- on_behalf and "every row, whole" ------------------------------------------------

def test_an_on_behalf_create_carries_the_union_of_the_on_behalf_grants_lists(dron1):
    clerk = PermissionSubject(user_id="cy", roles=("clerk", "treasurer"))
    rules = (
        PermissionRule.allow("role:clerk", ["create"], collection="gifts", fields=["amount"], on_behalf=True),
        PermissionRule.allow("role:treasurer", ["create"], collection="gifts", fields=["fund"],
                             on_behalf=True),
        PermissionRule.allow("role:clerk", ["create"], collection="gifts", fields=["memo"]),
    )
    record = {"owner_id": "donor", "amount": "5"}
    grant = object_permissions.check_create_on_behalf(clerk, policy=_policy(*rules),
                                                      collection="gifts", record=record)
    assert grant.allowed and grant.fields == frozenset({"amount", "fund"})
    legacy = object_permissions.check_create_on_behalf(clerk, policy=_policy(*rules, combining=None),
                                                       collection="gifts", record=record)
    assert legacy.allowed and legacy.fields is None


def test_a_deny_list_on_any_read_grant_means_not_every_row_whole_under_dron_1(dron1):
    whole = PermissionRule.allow("registered", ["read"], collection="tickets")
    own_without_cost = PermissionRule.allow("owner", ["read"], collection="tickets", denied_fields=["cost"])
    subject = PermissionSubject(user_id="sam")
    assert object_permissions.subject_reads_every_row(
        subject, "tickets", policy=_policy(whole, own_without_cost, combining=None))
    assert not object_permissions.subject_reads_every_row(
        subject, "tickets", policy=_policy(whole, own_without_cost))
    assert object_permissions.subject_reads_every_row(subject, "tickets", policy=_policy(whole))


# --- A4: schema field levels ------------------------------------------------------------

def _level(permissions, subject, *, combining=DRON_1, record=ROW):
    return object_field_permissions.field_access(
        {"name": "f", "permissions": permissions}, subject=subject,
        policy=_policy(combining=combining), record=record)


OWNER_AUDITOR = PermissionSubject(user_id="olga", roles=("auditor",))


def test_dron_1_takes_the_highest_matching_level(dron1):
    permissions = {"owner": "edit", "role:auditor": "read"}
    assert _level(permissions, OWNER_AUDITOR) == "edit"
    assert _level(permissions, OWNER_AUDITOR, combining=None) == "read"   # legacy: most restrictive


def test_hidden_wins_over_any_other_matching_level(dron1):
    permissions = {"owner": "edit", "role:auditor": "hidden"}
    assert _level(permissions, OWNER_AUDITOR) == "hidden"
    assert _level(permissions, OWNER_AUDITOR, combining=None) == "hidden"


def test_default_is_for_a_subject_no_entry_matches_not_one_more_level(dron1):
    permissions = {"edit": ["owner"], "default": "hidden"}
    assert _level(permissions, PermissionSubject(user_id="olga")) == "edit"
    assert _level(permissions, PermissionSubject(user_id="sam")) == "hidden"
    assert _level({"role:auditor": "read", "default": "edit"}, OWNER_AUDITOR) == "read"


def test_the_write_check_follows_the_level(dron1, tmp_path):
    schema = tmp_path / "schemas" / "tickets.json"
    schema.parent.mkdir(parents=True)
    schema.write_text(json.dumps({"fields": [
        {"name": "status", "permissions": {"owner": "edit", "role:auditor": "read"}}]}))
    for combining, expected in ((DRON_1, []), (None, ["status"])):
        assert object_field_permissions.denied_write_fields(
            "tickets", ["status"], subject=OWNER_AUDITOR, policy=_policy(combining=combining),
            record=ROW, base_dir=tmp_path) == expected


# --- the real paths -------------------------------------------------------------------

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "tickets",
         "fields": ["id", "title"]},
        {"effect": "allow", "principal": "role:support", "actions": ["read"], "collection": "tickets",
         "fields": ["id", "status", "notes"]},
        {"effect": "allow", "principal": "role:support", "actions": ["update"], "collection": "tickets",
         "fields": ["status"]},
        {"effect": "allow", "principal": "role:auditor", "actions": ["update"], "collection": "tickets"},
        {"effect": "allow", "principal": "role:support", "actions": ["create"], "collection": "tickets",
         "fields": ["title"]},
        {"effect": "allow", "principal": "role:clerk", "actions": ["create"], "collection": "tickets",
         "fields": ["title", "notes"]},
        {"effect": "allow", "principal": "role:clerk", "actions": ["create"], "collection": "tickets",
         "fields": ["title", "owner_id"], "on_behalf": True},
    ],
}
SCHEMA = {
    "fields": [
        {"name": "id"}, {"name": "owner_id"}, {"name": "title"}, {"name": "status"},
        {"name": "notes"}, {"name": "cost"},
        {"name": "level", "permissions": {"owner": "edit", "role:auditor": "read"}},
    ],
    "search": {"fields": ["title", "notes"], "result_fields": ["id", "title", "notes"]},
}


def _load_as_dron_1(monkeypatch):
    monkeypatch.setattr(object_permissions, "_COMBINING_PREVIEW", frozenset({DRON_1}))
    stored = object_permission_store.load_policy

    def as_dron_1(*args, **kwargs):
        return dataclasses.replace(stored(*args, **kwargs), combining=DRON_1)

    monkeypatch.setattr(object_permission_store, "load_policy", as_dron_1)


@pytest.fixture(params=["legacy", DRON_1])
def box(request, tmp_path, monkeypatch):
    """A box whose stored policy is legacy (a dron-1 file cannot be saved or
    read); for the dron-1 run each load is handed back as a dron-1 policy
    object, which only the preview lets the engine decide."""
    data_dir = tmp_path / "data"
    write_records(data_dir, "tickets",
                  "id\towner_id\ttitle\tstatus\tnotes\tcost\tlevel\n"
                  "t1\tolga\tPrinter\topen\tzebra toner\t9\tlow\n"
                  "t2\tpete\tMonitor\tclosed\tcable\t4\tlow\n")
    schema = data_dir / "schemas" / "tickets.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(json.dumps(SCHEMA))
    save_permission_policy(data_dir, POLICY)
    if request.param == DRON_1:
        _load_as_dron_1(monkeypatch)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    enable_admin_token(monkeypatch)
    return request.param


def _as(user, *roles):
    headers = [("x-dbbasic-user-id", user)]
    if roles:
        headers.append(("x-dbbasic-roles", ",".join(roles)))
    return headers


def _put(path, body, headers):
    return request(path, method="PUT", body=json.dumps(body).encode(),
                   headers=[*headers, ("content-type", "application/json")])


def test_get_and_list_show_the_union(box):
    expected = ({"id", "title", "status", "notes"} if box == DRON_1 else {"id", "title"})
    status, _, body = request("/collections/tickets/records/t1", headers=_as("sam", "support"))
    assert status == 200 and set(body["record"]) == expected
    status, _, body = request("/collections/tickets/records", headers=_as("sam", "support"))
    assert status == 200 and [set(row) for row in body["records"]] == [expected, expected]


def test_search_matches_and_returns_a_field_only_the_union_shows(box):
    status, _, body = request("/api/search", query_string="q=zebra", headers=_as("sam", "support"))
    assert status == 200
    if box == DRON_1:
        assert body["results"]["tickets"] == [{"id": "t1", "title": "Printer", "notes": "zebra toner"}]
    else:
        assert body["results"].get("tickets", []) == []    # notes were redacted before matching


def test_a_list_filter_may_use_a_field_only_the_union_shows(box):
    status, _, body = request("/collections/tickets/records", query_string="status=open",
                              headers=_as("sam", "support"))
    if box == DRON_1:
        assert status == 200 and [row["id"] for row in body["records"]] == ["t1"]
    else:
        assert status == 400                                  # status is not readable, so not filterable


def test_an_update_naming_a_field_outside_the_update_union_is_refused(box):
    status, _, body = _put("/collections/tickets/records/t1", {"title": "Changed"}, _as("sam", "support"))
    if box == DRON_1:
        assert (status, body["code"], body["denied_fields"]) == (403, "forbidden", ["title"])
        stored = request("/collections/tickets/records/t1", headers=_as("ada", "admin"))[2]["record"]
        assert stored["title"] == "Printer", "nothing was written"
    else:
        assert status == 200                                  # legacy: rule lists bind reads only
    assert _put("/collections/tickets/records/t1", {"status": "closed"}, _as("sam", "support"))[0] == 200


def _post(body, headers):
    return request("/collections/tickets/records", method="POST", body=json.dumps(body).encode(),
                   headers=[*headers, ("content-type", "application/json")])


def test_a_create_naming_a_field_outside_the_create_union_is_refused(box):
    status, _, body = _post({"title": "New", "notes": "n"}, _as("sam", "support"))
    if box == DRON_1:
        assert (status, body["denied_fields"]) == (403, ["notes"])
    else:
        assert status == 201
    assert _post({"title": "New"}, _as("sam", "support"))[0] == 201
    # owner_id is a key like any other when the client sends it (the
    # server's own stamp, when it is left out, is not judged).
    status, _, body = _post({"title": "New", "owner_id": "sam"}, _as("sam", "support"))
    if box == DRON_1:
        assert (status, body["denied_fields"]) == (403, ["owner_id"])
    else:
        assert status == 201


@pytest.mark.parametrize("mode", ["legacy", DRON_1])
def test_an_on_behalf_create_is_also_bound_by_the_on_behalf_grants_lists(mode, monkeypatch):
    """The clerk's plain create rule lists notes; the on_behalf grant, the
    only one that lets a row be created for someone else, does not. (A
    signed-in session, not trusted headers: the on_behalf step runs only
    for a caller the server knows as a user.)"""
    with Sandbox([]) as sandbox:
        sandbox.add_user("cy", roles=["clerk"])
        sandbox.add_user("pete")
        write_records(sandbox.data_dir, "tickets", "id\towner_id\ttitle\tnotes\n")
        schema = sandbox.data_dir / "schemas" / "tickets.json"
        schema.parent.mkdir(parents=True, exist_ok=True)
        schema.write_text(json.dumps(SCHEMA))
        save_permission_policy(sandbox.data_dir, POLICY)
        if mode == DRON_1:
            _load_as_dron_1(monkeypatch)
        status, body = sandbox.call("cy", "POST", "/collections/tickets/records",
                                    {"title": "For Pete", "notes": "n", "owner_id": "pete"})
        if mode == DRON_1:
            assert (status, body["denied_fields"]) == (403, ["notes"])
        else:
            assert status == 201
        assert sandbox.call("cy", "POST", "/collections/tickets/records", {"title": "Mine", "notes": "n"})[0] == 201
        assert sandbox.call("cy", "POST", "/collections/tickets/records",
                            {"title": "For Pete", "owner_id": "pete"})[0] == 201


def test_an_owner_who_is_also_an_auditor_may_edit_the_field_under_dron_1(box):
    status, _, body = _put("/collections/tickets/records/t1", {"level": "high"}, _as("olga", "auditor"))
    if box == DRON_1:
        assert status == 200
    else:
        assert (status, body["denied_fields"]) == (403, ["level"])


# --- the property: the engine against a reference written from the design text ---------

UNIVERSE = ("id", "owner_id", "status", "a", "b", "c", "d")
PRINCIPALS = ("public", "registered", "role:x", "role:y", "role:z", "user:u", "user:v")


def reference_visible(rules, roles, action, record):
    """docs/permissions-model.md, "dron-1: field lists and field levels",
    as plain set algebra over JSON-shaped rules. None means refused."""
    mine = {"public", "registered", "user:u"} | {f"role:{r}" for r in roles}

    def reaches(rule):
        return (action in rule["actions"] and rule["principal"] in mine
                and all(record.get(k) == v for k, v in rule.get("row_filter", {}).items()))

    for rule in rules:
        if rule["effect"] == "require" and reaches({**rule, "row_filter": {}}) and not reaches(rule):
            return None
    granting = [rule for rule in rules if rule["effect"] == "allow" and reaches(rule)]
    if not granting:
        return None                       # no fallback: the row is not the subject's
    union: set[str] = set()
    for rule in granting:
        union |= set(UNIVERSE) if rule.get("fields") is None else set(rule["fields"])
    veto: set[str] = set()
    for rule in granting:
        veto |= set(rule.get("denied_fields", ()))
    return union - veto


def _random_rule(rng):
    if rng.random() < 0.1:
        return {"effect": "require", "principal": rng.choice(PRINCIPALS), "collection": "t",
                "actions": rng.sample(["read", "update"], rng.randint(1, 2)),
                "row_filter": {"status": rng.choice(["open", "closed"])}}
    rule = {"effect": "allow", "principal": rng.choice(PRINCIPALS), "collection": "t",
            "actions": rng.sample(["read", "update"], rng.randint(1, 2))}
    if rng.random() < 0.6:
        rule["fields"] = rng.sample(UNIVERSE, rng.randint(0, len(UNIVERSE)))
    if rng.random() < 0.4:
        rule["denied_fields"] = rng.sample(UNIVERSE, rng.randint(1, 3))
    if rng.random() < 0.3:
        rule["row_filter"] = {"status": rng.choice(["open", "closed"])}
    return rule


def test_dron_1_field_lists_match_the_reference_on_random_policies(dron1):
    rng = random.Random(20261206)
    checked = 0
    for _ in range(3000):
        rules = [_random_rule(rng) for _ in range(rng.randint(1, 6))]
        roles = tuple(rng.sample(["x", "y", "z"], rng.randint(0, 3)))
        action = rng.choice(["read", "update"])
        record = {name: "v" for name in UNIVERSE}
        record.update(id="r1", owner_id="someone-else", status=rng.choice(["open", "closed"]))
        policy = PermissionPolicy(
            access_mode="role_based", combining=DRON_1,
            rules=tuple(object_permissions.rule_from_dict(rule) for rule in rules))
        decision = object_permissions.check_permission(
            PermissionSubject(user_id="u", roles=roles), action, policy=policy,
            collection="t", record=record)
        expected = reference_visible(rules, roles, action, record)
        got = set(object_permissions.apply_rule_field_lists(record, decision)) if decision.allowed else None
        assert got == expected, (rules, roles, action, record)
        checked += expected is not None
    assert checked > 500, "the generator must reach granted cases"


LEVELS = ("edit", "read", "hidden")


def reference_level(permissions, roles, owner):
    mine = {"public", "registered", "user:u"} | {f"role:{r}" for r in roles} | ({"owner"} if owner else set())
    matching = [level for principal, level in permissions.items() if principal != "default" and principal in mine]
    if matching:
        return "hidden" if "hidden" in matching else max(matching, key=("hidden", "read", "edit").index)
    return permissions.get("default")


def test_dron_1_schema_levels_match_the_reference_on_random_fields(dron1):
    rng = random.Random(4)
    for _ in range(3000):
        principals = rng.sample((*PRINCIPALS, "owner"), rng.randint(0, 4))
        permissions = {principal: rng.choice(LEVELS) for principal in principals}
        if rng.random() < 0.5:
            permissions["default"] = rng.choice(LEVELS)
        roles = tuple(rng.sample(["x", "y", "z"], rng.randint(0, 3)))
        owner = rng.random() < 0.5
        got = object_field_permissions.field_access(
            {"name": "f", "permissions": permissions or None},
            subject=PermissionSubject(user_id="u", roles=roles), policy=_policy(),
            record={"owner_id": "u" if owner else "w"})
        assert got == reference_level(permissions, roles, owner), (permissions, roles, owner)


# --- legacy is unchanged ----------------------------------------------------------------

def test_legacy_still_takes_the_first_allows_lists_and_the_most_restrictive_level():
    decision = _read(_policy(EVERYONE_TITLE, SUPPORT_NOTES, combining=None), SUPPORT, record=ROW)
    assert decision.fields == frozenset({"id", "title"})
    assert _level({"owner": "edit", "role:auditor": "read"}, OWNER_AUDITOR, combining="legacy") == "read"


def test_legacy_write_check_does_not_read_the_decisions(tmp_path):
    decision = object_permissions.PermissionDecision.allow("x", fields=["title"])
    assert object_field_permissions.denied_write_fields(
        "tickets", ["status"], subject=SUPPORT, policy=_policy(combining=None),
        decisions=(decision,), base_dir=tmp_path) == []


# --- dron-1 stays refused from a save and from a file ------------------------------------

def test_the_preview_is_off_unless_a_test_turns_it_on():
    assert object_permissions._COMBINING_PREVIEW == frozenset()
    assert DRON_1 not in object_permissions.COMBINING_AVAILABLE
    with pytest.raises(ValueError, match="not available on this server yet"):
        _read(_policy(EVERYONE_TITLE), SUPPORT, record=ROW)


def test_only_the_engine_reads_the_preview_switch():
    """No route, setting or loader may turn dron-1 on: the switch is named
    nowhere outside object_permissions (and tests)."""
    readers = sorted(
        str(path.relative_to(ROOT)) for path in ROOT.rglob("*.py")
        if "_COMBINING_PREVIEW" in path.read_text(encoding="utf-8", errors="replace")
        and path.relative_to(ROOT).parts[0] not in ("tests", ".git")
        and not path.relative_to(ROOT).parts[0].startswith(".venv"))
    assert readers == ["object_permissions.py"]


def test_with_the_preview_on_a_save_naming_dron_1_is_still_refused(dron1, tmp_path):
    with pytest.raises(object_permissions.PolicyDeclarationError, match="not available on this server yet"):
        object_permission_store.replace_policy({**POLICY, "combining": DRON_1}, tmp_path)
    assert not object_permission_store.policy_path(tmp_path).exists()


def test_with_the_preview_on_a_stored_dron_1_file_still_fails_closed(dron1, tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(data_dir, "tickets", "id\towner_id\ttitle\nt1\tolga\tPrinter\n")
    path = object_permission_store.policy_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**POLICY, "combining": DRON_1}))
    with pytest.raises(ValueError, match="not available on this server yet"):
        object_permission_store.load_policy(data_dir)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    enable_admin_token(monkeypatch)
    status, _, body = request("/collections/tickets/records", headers=_as("sam", "support"))
    assert (status, body.get("code")) == (503, "permission_policy_unavailable")


# --- a field granted only on some rows (the review's cross-rule probe) -------------------
#
# The collection-level answer is the union over every rule that might grant a
# row, so it decides only which fields may be FILTERED on; every row is then
# decided, redacted and filter-checked on its own decision. These pin that a
# field one rule grants on open rows never leaks from a closed row, by the
# row itself, by a filter on its hidden value, or by search.

PROBE_POLICY = {"access_mode": "role_based", "rules": [
    {"effect": "allow", "principal": "registered", "actions": ["read"], "collection": "tickets",
     "fields": ["id", "title", "status"]},
    {"effect": "allow", "principal": "role:support", "actions": ["read"], "collection": "tickets",
     "fields": ["id", "notes"], "row_filter": {"status": "open"}},
    {"effect": "allow", "principal": "role:support", "actions": ["read"], "collection": "tickets",
     "fields": ["id"], "denied_fields": ["cost"], "row_filter": {"status": "closed"}},
]}
PROBE_SCHEMA = {"fields": [{"name": name} for name in ("id", "owner_id", "title", "status", "notes", "cost")],
                "search": {"fields": ["title", "notes"], "result_fields": ["id", "title", "notes"]}}


@pytest.fixture(params=["legacy", DRON_1])
def probe(request, tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    write_records(data_dir, "tickets",
                  "id\towner_id\ttitle\tstatus\tnotes\tcost\n"
                  "t1\tolga\tPrinter\topen\tzebra toner\t9\n"
                  "t2\tpete\tMonitor\tclosed\tcable secret\t4\n")
    schema = data_dir / "schemas" / "tickets.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(json.dumps(PROBE_SCHEMA))
    save_permission_policy(data_dir, PROBE_POLICY)
    if request.param == DRON_1:
        _load_as_dron_1(monkeypatch)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    enable_admin_token(monkeypatch)
    return request.param


def test_a_field_granted_on_open_rows_shows_on_the_open_row_only(probe):
    status, _, body = request("/collections/tickets/records", headers=_as("sam", "support"))
    assert status == 200
    shown = {row["id"]: set(row) for row in body["records"]}
    if probe == DRON_1:
        assert shown == {"t1": {"id", "title", "status", "notes"}, "t2": {"id", "title", "status"}}
    else:
        assert shown == {"t1": {"id", "title", "status"}, "t2": {"id", "title", "status"}}


@pytest.mark.parametrize("query, dron_1_ids", [
    ("notes=zebra%20toner", ["t1"]),      # the open row's notes are readable: it matches
    ("notes=cable%20secret", []),         # the closed row's notes are hidden: no oracle on them
])
def test_a_filter_on_a_field_hidden_on_some_rows_matches_only_where_it_is_shown(probe, query, dron_1_ids):
    status, _, body = request("/collections/tickets/records", query_string=query, headers=_as("sam", "support"))
    if probe == DRON_1:
        assert status == 200 and [row["id"] for row in body["records"]] == dron_1_ids
    else:
        assert status == 400                  # legacy: the first rule's list has no notes


@pytest.mark.parametrize("query", ["cost=4", "cost=9"])
def test_a_vetoed_field_is_not_filterable(probe, query):
    status, _, body = request("/collections/tickets/records", query_string=query, headers=_as("sam", "support"))
    assert status == 400 and "not filterable" in body["error"]


@pytest.mark.parametrize("term, dron_1_ids", [("cable", []), ("zebra", ["t1"])])
def test_search_does_not_match_a_field_hidden_on_that_row(probe, term, dron_1_ids):
    status, _, body = request("/api/search", query_string=f"q={term}", headers=_as("sam", "support"))
    assert status == 200
    found = [row["id"] for row in body["results"].get("tickets", [])]
    assert found == (dron_1_ids if probe == DRON_1 else [])


# --- every place that acts on the mode refuses a dron-1 policy it may not decide ----------

_ADMIN = PermissionSubject(user_id="ada", roles=("admin",))
MODE_READERS = {
    "schema level (a field with permissions)": lambda tmp: object_field_permissions.field_access(
        {"name": "f", "permissions": {"owner": "edit"}}, subject=SUPPORT, policy=_policy(SUPPORT_NOTES),
        record=ROW),
    "schema level (a field without)": lambda tmp: object_field_permissions.field_access(
        {"name": "f"}, subject=SUPPORT, policy=_policy(SUPPORT_NOTES), record=ROW),
    "write check": lambda tmp: object_field_permissions.denied_write_fields(
        "tickets", ["title"], subject=SUPPORT, policy=_policy(SUPPORT_NOTES), base_dir=tmp),
    "on_behalf, even for an admin": lambda tmp: object_permissions.check_create_on_behalf(
        _ADMIN, policy=_policy(SUPPORT_NOTES), collection="tickets", record=ROW),
    "every row whole, even for an admin": lambda tmp: object_permissions.subject_reads_every_row(
        _ADMIN, "tickets", policy=_policy(SUPPORT_NOTES)),
    "the engine, even for an admin": lambda tmp: object_permissions.check_permission(
        _ADMIN, "read", policy=_policy(SUPPORT_NOTES), collection="tickets"),
}


@pytest.mark.parametrize("reader", MODE_READERS.values(), ids=MODE_READERS.keys())
def test_each_place_that_acts_on_the_mode_refuses_dron_1_without_the_preview(reader, tmp_path):
    """Defence in depth: only policy_from_dict stands between a file and the
    engine, so a dron-1 policy object built some other way must be refused
    by every reader of the mode, not decided by some and refused by others
    (object_permissions.decides_dron_1)."""
    with pytest.raises(ValueError, match="not available on this server yet"):
        reader(tmp_path)


def test_decides_dron_1_is_false_for_legacy_and_refuses_an_unknown_mode():
    for mode in ("dron-2", "Legacy"):
        with pytest.raises(ValueError, match="must be one of"):
            object_permissions.decides_dron_1(_policy(combining=mode))
    assert object_permissions.decides_dron_1(_policy(combining=None)) is False
    assert object_permissions.decides_dron_1(_policy(combining="legacy")) is False
    assert object_permissions.decides_dron_1(None) is False


# --- switching to dron-1 names the rules that start limiting writes ----------------------

def test_a_restore_switching_to_dron_1_names_the_rules_whose_lists_start_limiting_writes():
    """Under legacy a rule's field lists bind reads only; under dron-1 a
    read+update rule with `fields` starts refusing an update sending any
    other key. The restore difference says so, by rule."""
    import object_policy_diff

    def as_dict(rules, combining=None):
        payload = {"access_mode": "role_based", "rules": rules, **({"combining": combining} if combining else {})}
        policy = object_permissions.policy_from_dict({k: v for k, v in payload.items() if k != "combining"})
        return {**object_permissions.policy_to_dict(policy), **({"combining": combining} if combining else {})}

    rules = [
        {"effect": "allow", "principal": "role:support", "actions": ["read", "update"],
         "collection": "tickets", "fields": ["status"]},
        {"effect": "allow", "principal": "registered", "actions": ["read"],
         "collection": "tickets", "fields": ["title"]},
        {"effect": "allow", "principal": "role:clerk", "actions": ["create"],
         "collection": "tickets", "denied_fields": ["cost"]},
    ]
    diff = object_policy_diff.compute_policy_diff(as_dict(rules), as_dict(rules, DRON_1))
    [change] = diff["changes"]
    assert (change["kind"], change["effect"]) == ("combining", "loosens")
    assert "2 allow rules with a field list will also refuse a create or update" in change["text"]
    assert len(change["write_limiting_rules"]) == 2
    assert all("registered" not in line for line in change["write_limiting_rules"])
    back = object_policy_diff.compute_policy_diff(as_dict(rules, DRON_1), as_dict(rules))["changes"][0]
    assert "write_limiting_rules" not in back
