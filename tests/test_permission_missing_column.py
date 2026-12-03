"""A row filter never matches a field the record does not have.

What broke. ``_condition_matches`` compared a scalar ``eq`` as
``actual == _string_value(resolved)``. Both sides can be None: ``actual``
when the record dict has no such key (the collection's records.tsv header
has no such column -- a column exists only once some record was written
with it), ``resolved`` when a $-variable resolves to nothing (``$user_id``
for an anonymous visitor, ``$account_id`` for a signed-in user with no
account) or the rule says a literal null. None == None, the rule matched,
and the subject got every row -- to read, and to update or delete where the
rule's actions said so. The same column present but empty was always
refused ("" != None), so the hole closed itself the first time anyone wrote
the field, which is how it went unnoticed.

Every other positive operator already refused a None ``actual`` (``in``,
the tuple-membership branch ``$accessible_projects`` takes, the ordered
ops). Scalar ``eq`` was the one gap.

The rule now, which an index planner has to mirror exactly -- it is pinned
as a table in ``COMPARISON_TABLE`` below:

  A positive condition (eq, in, gte/lte/gt/lt) never matches a field that
  is missing or None. Where the expected value comes from -- a $-variable
  or a literal -- makes no difference, and neither does the rule's effect:
  allow and deny rules run the one comparison.

``ne`` is deliberately unchanged by this fix (see
``test_ne_is_unchanged_and_is_not_the_negation_of_eq_for_a_null_value``).

Each test that would have failed against the old engine says so. That was
checked by running this file against the module from
``git show HEAD:object_permissions.py`` (pre-fix) and against a build with
the one-line fix reverted.
"""

import json

import pytest

from test_object_server import request, save_permission_policy, write_records

import object_api_keys
import object_identity
import object_permissions as permissions
import object_records
import object_server

MISSING = object()

ANONYMOUS = permissions.PermissionSubject.anonymous()
NO_ACCOUNT = permissions.PermissionSubject(user_id="7")
NO_ACCOUNT_WITH_ROLE = permissions.PermissionSubject(user_id="7", roles=("sales",))
NO_ACCOUNT_SUBSCRIBER = permissions.PermissionSubject(user_id="7", subscriptions=("pro",))
ACME_MEMBER = permissions.PermissionSubject(user_id="7", account_id="acme")
# Subjects with authority but no user id. The server builds these only from
# trusted identity headers (roles/account/subscriptions sent without a user
# id); the engine has to be safe for them regardless.
ROLE_NO_USER = permissions.PermissionSubject(roles=("sales",))
ACCOUNT_NO_USER = permissions.PermissionSubject(account_id="acme")
SUBSCRIBER_NO_USER = permissions.PermissionSubject(subscriptions=("pro",))

WRITE_ACTIONS = (permissions.READ, permissions.UPDATE, permissions.DELETE)


def record_with(field, value, **extra):
    """A record whose ``field`` is absent (MISSING), None, or a value."""
    record = {"id": "r1", "name": "x", **extra}
    if value is not MISSING:
        record[field] = value
    return record


def allow_policy(principal, row_filter, *, collection="things"):
    return permissions.PermissionPolicy(
        access_mode="role_based",
        rules=(
            permissions.PermissionRule.allow(
                principal, WRITE_ACTIONS, collection=collection, row_filter=row_filter
            ),
        ),
    )


# (principal, subject, variable, field) -- every principal kind that admits a
# subject for whom the variable resolves to None. `registered`, `owner` and
# `user:N` require a user id, so they can only be reached with $account_id;
# `account:X` requires an account id, so only with $user_id.
UNRESOLVED_VARIABLE_CASES = [
    ("public", ANONYMOUS, "$user_id", "owner_id"),
    ("role:sales", ROLE_NO_USER, "$user_id", "owner_id"),
    ("account:acme", ACCOUNT_NO_USER, "$user_id", "owner_id"),
    ("subscription:pro", SUBSCRIBER_NO_USER, "$user_id", "owner_id"),
    ("public", ANONYMOUS, "$account_id", "customer_account_id"),
    ("public", NO_ACCOUNT, "$account_id", "customer_account_id"),
    ("registered", NO_ACCOUNT, "$account_id", "customer_account_id"),
    ("owner", NO_ACCOUNT, "$account_id", "customer_account_id"),
    ("role:sales", NO_ACCOUNT_WITH_ROLE, "$account_id", "customer_account_id"),
    ("user:7", NO_ACCOUNT, "$account_id", "customer_account_id"),
    ("subscription:pro", NO_ACCOUNT_SUBSCRIBER, "$account_id", "customer_account_id"),
]

# The three spellings of an `eq` a rule can use. All reach the same line.
EQ_SHAPES = {
    "bare": lambda value: value,
    "op-eq": lambda value: {"op": "eq", "value": value},
    "anded-list": lambda value: [{"op": "eq", "value": value}, {"op": "ne", "value": "zzz"}],
}


@pytest.mark.parametrize("field_state", [MISSING, None], ids=["column-missing", "value-None"])
@pytest.mark.parametrize("shape", sorted(EQ_SHAPES))
@pytest.mark.parametrize(
    "principal, subject, variable, field",
    UNRESOLVED_VARIABLE_CASES,
    ids=[f"{c[0]}-{c[2]}-{i}" for i, c in enumerate(UNRESOLVED_VARIABLE_CASES)],
)
def test_a_variable_that_resolves_to_nothing_never_matches_a_row_without_the_field(
    principal, subject, variable, field, shape, field_state
):
    """FAILED before the fix (all 66 cases): the rule matched and the subject
    could read, update and delete every row. Why it matters: the subject here
    has, by construction, no identity for the rule to be about."""
    policy = allow_policy(principal, {field: EQ_SHAPES[shape](variable)})
    # owner_id=7 so that the `owner` principal itself matches and the row
    # filter is what is under test.
    record = record_with(field, field_state, **({"owner_id": "7"} if principal == "owner" else {}))

    decision = permissions.check_permission(
        subject, permissions.READ, policy=policy, collection="things", record=record
    )
    if principal != "owner":
        assert decision.allowed is False, decision
        for action in (permissions.UPDATE, permissions.DELETE):
            assert permissions.check_permission(
                subject, action, policy=policy, collection="things", record=record
            ).allowed is False
    else:
        # An owner keeps their own row either way, so `allowed` cannot tell
        # the two engines apart here; the reason can. It has to be the owner
        # fallback, not the account rule that used to match by accident
        # (reason "owner rule") and would have carried that rule's
        # fields/denied_fields with it.
        assert decision.allowed is True
        assert decision.reason == "record owner"


@pytest.mark.parametrize("field_state", [MISSING, None], ids=["column-missing", "value-None"])
@pytest.mark.parametrize("shape", sorted(EQ_SHAPES))
@pytest.mark.parametrize(
    "principal, subject",
    [("public", ANONYMOUS), ("registered", NO_ACCOUNT), ("account:acme", ACME_MEMBER)],
    ids=["public", "registered", "account"],
)
def test_a_literal_null_filter_value_never_matches_a_row_without_the_field(
    principal, subject, shape, field_state
):
    """FAILED before the fix. A literal null was the same trap as an
    unresolved variable: it matched every row while the column was absent
    and no row once it existed. Nothing documented, tested or shipped relied
    on it, and object_rollups/object_materialize refuse a null filter value
    outright; this pins that the permission engine now agrees with them."""
    policy = allow_policy(principal, {"archived_by": EQ_SHAPES[shape](None)})
    record = record_with("archived_by", field_state)

    for action in WRITE_ACTIONS:
        assert permissions.check_permission(
            subject, action, policy=policy, collection="things", record=record
        ).allowed is False


def test_the_documented_account_sharing_rule_was_safe_only_because_of_its_principal():
    """docs/permissions-model.md shows `account:customer-acme` +
    `{"customer_account_id": "$account_id"}`. That exact rule was never
    exploitable -- the principal already requires the account id to be
    non-None -- but the same row filter under `registered` was (FAILED before
    the fix), and that is the obvious generalisation ("each customer sees
    their own invoices") a reader would write next."""
    invoice = {"id": "i1", "total": "100"}  # no customer_account_id column

    documented = allow_policy(
        "account:customer-acme", {"customer_account_id": "$account_id"}, collection="invoices"
    )
    assert permissions.check_permission(
        NO_ACCOUNT, permissions.READ, policy=documented, collection="invoices", record=invoice
    ).allowed is False

    generalised = allow_policy(
        "registered", {"customer_account_id": "$account_id"}, collection="invoices"
    )
    assert permissions.check_permission(
        NO_ACCOUNT, permissions.READ, policy=generalised, collection="invoices", record=invoice
    ).allowed is False


def test_a_multi_field_filter_is_not_carried_by_its_other_fields():
    """FAILED before the fix: with the identity clause matching by accident,
    the rule reduced to its literal clause alone."""
    policy = allow_policy("public", {"status": "open", "owner_id": "$user_id"})

    assert permissions.check_permission(
        ANONYMOUS, permissions.READ, policy=policy, collection="things",
        record={"id": "r1", "status": "open"},
    ).allowed is False


def test_a_transition_guard_is_not_satisfied_by_an_identity_that_is_nothing():
    """FAILED before the fix. Schema transition guards (`when` clauses, 80 of
    them shipped, all `{"owner_id"|"assigned_to": "$user_id"}`) reuse this
    evaluator through record_matches_filter, so the same None == None let a
    subject with no user id make an owner-only move on a row with no owner
    column."""
    assert permissions.record_matches_filter({"id": "o1"}, {"owner_id": "$user_id"}, ANONYMOUS) is False
    assert permissions.record_matches_filter(
        {"id": "o1", "owner_id": None}, {"owner_id": "$user_id"}, ANONYMOUS
    ) is False


@pytest.mark.parametrize("field_state", [MISSING, None], ids=["column-missing", "value-None"])
def test_a_deny_rule_does_not_fire_on_an_identity_that_is_nothing(field_state):
    """FAILED before the fix, in the other direction: the deny rule matched
    by the same accident and refused a row it had no claim on
    (over-restrictive, not a leak). Allow and deny share one comparison, so
    the deny now behaves on a missing column exactly as it always did on an
    empty one. Why pin it: "nobody may delete their own submission" must not
    turn into "nobody anonymous may delete anything" depending on whether a
    column happens to have been written yet."""
    policy = permissions.PermissionPolicy(
        access_mode="role_based",
        rules=(
            permissions.PermissionRule.deny(
                "public", [permissions.READ], collection="things", row_filter={"owner_id": "$user_id"}
            ),
            permissions.PermissionRule.allow("public", [permissions.READ], collection="things"),
        ),
    )

    def decide(record):
        return permissions.check_permission(
            ANONYMOUS, permissions.READ, policy=policy, collection="things", record=record
        ).allowed

    assert decide(record_with("owner_id", field_state)) is True
    assert decide(record_with("owner_id", "")) is True  # always was
    # ...and the deny still fires for the identity it is actually about.
    assert permissions.check_permission(
        NO_ACCOUNT, permissions.READ, policy=policy, collection="things",
        record=record_with("owner_id", "7"),
    ).allowed is False


# --- what was never affected: pinned so it stays that way --------------------

SET_VARIABLES = [
    "$accessible_projects",
    "$owned_projects",
    "$writable_projects",
    "$shared_records",
    "$writable_shared_records",
]


@pytest.mark.parametrize("field_state", [MISSING, None, ""], ids=["missing", "None", "empty"])
@pytest.mark.parametrize("shape", ["bare", "op-eq", "op-in"])
@pytest.mark.parametrize("variable", SET_VARIABLES)
@pytest.mark.parametrize("subject", [ANONYMOUS, NO_ACCOUNT], ids=["anonymous", "no-grants"])
def test_an_empty_grant_set_matches_no_row(subject, variable, shape, field_state):
    """Passed before and after: the membership branch always guarded a None
    field, and an empty set has no "" in it. A user with no project grants
    must not see the rows that have no project."""
    value = variable if shape == "bare" else {"op": shape.removeprefix("op-"), "value": variable}
    policy = allow_policy("public", {"project_id": value})

    assert permissions.check_permission(
        subject, permissions.READ, policy=policy, collection="things",
        record=record_with("project_id", field_state),
    ).allowed is False


@pytest.mark.parametrize("field_state", [MISSING, None, ""], ids=["missing", "None", "empty"])
@pytest.mark.parametrize("value", ["$user_id", "$account_id", None, [None], (None,), ()])
def test_in_never_matches_a_row_without_the_field(value, field_state):
    """Passed before and after. `in` is the operator the scalar `eq` now
    agrees with."""
    policy = allow_policy("public", {"owner_id": {"op": "in", "value": value}})

    assert permissions.check_permission(
        ANONYMOUS, permissions.READ, policy=policy, collection="things",
        record=record_with("owner_id", field_state),
    ).allowed is False


@pytest.mark.parametrize("action", WRITE_ACTIONS)
def test_the_owner_fallback_never_treated_a_missing_owner_as_the_anonymous_visitor(action):
    """Passed before and after: _subject_owns refuses a None user id before
    it compares anything, so neither the `owner` principal nor the
    record-owner fallback had the None == None problem."""
    ownerless = {"id": "r1", "name": "x"}
    private = permissions.PermissionPolicy(access_mode="private")
    owner_rule = permissions.PermissionPolicy(
        access_mode="role_based",
        rules=(permissions.PermissionRule.allow("owner", WRITE_ACTIONS, collection="things"),),
    )

    for policy in (private, owner_rule):
        for record in (ownerless, {**ownerless, "owner_id": None}, {**ownerless, "owner_id": ""}):
            assert permissions.check_permission(
                ANONYMOUS, action, policy=policy, collection="things", record=record
            ).allowed is False


# --- the normal cases still work ---------------------------------------------


@pytest.mark.parametrize("shape", sorted(EQ_SHAPES))
def test_a_resolved_variable_still_matches_the_row_that_has_it(shape):
    owner_policy = allow_policy("registered", {"owner_id": EQ_SHAPES[shape]("$user_id")})
    account_policy = allow_policy("registered", {"customer_account_id": EQ_SHAPES[shape]("$account_id")})

    for action in WRITE_ACTIONS:
        assert permissions.check_permission(
            NO_ACCOUNT, action, policy=owner_policy, collection="things",
            record={"id": "r1", "owner_id": "7"},
        ).allowed is True
        assert permissions.check_permission(
            ACME_MEMBER, action, policy=account_policy, collection="things",
            record={"id": "r1", "customer_account_id": "acme"},
        ).allowed is True


@pytest.mark.parametrize("stored", ["8", "", MISSING, None], ids=["other", "empty", "missing", "None"])
def test_a_resolved_variable_still_refuses_every_other_row(stored):
    """Another value and an empty column were always refused; a missing
    column was too when the variable resolved (None != "7"). All four are
    the same answer now for the same reason."""
    owner_policy = allow_policy("registered", {"owner_id": "$user_id"})
    account_policy = allow_policy("registered", {"customer_account_id": "$account_id"})
    other_owner = permissions.PermissionSubject(user_id="9", account_id="acme")

    assert permissions.check_permission(
        other_owner, permissions.READ, policy=owner_policy, collection="things",
        record=record_with("owner_id", stored),
    ).allowed is False
    assert permissions.check_permission(
        other_owner, permissions.READ, policy=account_policy, collection="things",
        record=record_with("customer_account_id", "globex" if stored == "8" else stored),
    ).allowed is False


def test_a_column_present_but_empty_is_refused_for_an_unresolved_variable():
    """The case that always worked, and the reason the bug hid."""
    for subject, row_filter in (
        (ANONYMOUS, {"owner_id": "$user_id"}),
        (NO_ACCOUNT, {"customer_account_id": "$account_id"}),
    ):
        field = next(iter(row_filter))
        assert permissions.check_permission(
            subject, permissions.READ, policy=allow_policy("public", row_filter),
            collection="things", record=record_with(field, ""),
        ).allowed is False


def test_literal_filters_keep_their_meaning():
    """A literal "" still selects the rows whose field is present and empty
    ("rows with no project") -- and, as before, not rows of a file that has
    no such column at all. Literal values and membership are untouched."""
    subject = ANONYMOUS
    matches = permissions.record_matches_filter

    assert matches({"project_id": ""}, {"project_id": ""}, subject) is True
    assert matches({}, {"project_id": ""}, subject) is False
    assert matches({"project_id": "p1"}, {"project_id": ""}, subject) is False
    assert matches({"status": "open"}, {"status": "open"}, subject) is True
    assert matches({"status": "shut"}, {"status": "open"}, subject) is False
    assert matches({}, {"status": "open"}, subject) is False
    assert matches({"n": 5}, {"n": "5"}, subject) is True  # values compare as strings
    granted = permissions.PermissionSubject(user_id="8", project_ids=("p1", "p2"))
    assert matches({"project_id": "p2"}, {"project_id": "$accessible_projects"}, granted) is True
    assert matches({"project_id": "p3"}, {"project_id": "$accessible_projects"}, granted) is False


# --- the comparison table an index planner must mirror -----------------------

SEVEN = permissions.PermissionSubject(user_id="7", project_ids=("p1",))

# (operator shape, expected, subject, {field state: matches?})
COMPARISON_TABLE = [
    # eq, scalar. None expected -> never. Otherwise string equality, and a
    # missing/None field equals nothing.
    ("eq", "$user_id", ANONYMOUS, {"missing": False, "None": False, "empty": False, "7": False}),
    ("eq", "$account_id", SEVEN, {"missing": False, "None": False, "empty": False, "7": False}),
    ("eq", None, SEVEN, {"missing": False, "None": False, "empty": False, "7": False}),
    ("eq", "$user_id", SEVEN, {"missing": False, "None": False, "empty": False, "7": True}),
    ("eq", "7", SEVEN, {"missing": False, "None": False, "empty": False, "7": True}),
    ("eq", "", SEVEN, {"missing": False, "None": False, "empty": True, "7": False}),
    # eq with a set-valued $-variable is membership.
    ("eq", "$accessible_projects", ANONYMOUS, {"missing": False, "None": False, "empty": False, "p1": False}),
    ("eq", "$accessible_projects", SEVEN, {"missing": False, "None": False, "empty": False, "p1": True}),
    # in: membership over the non-None members; a scalar is a set of one.
    ("in", "$user_id", ANONYMOUS, {"missing": False, "None": False, "empty": False, "7": False}),
    ("in", "$user_id", SEVEN, {"missing": False, "None": False, "empty": False, "7": True}),
    ("in", None, SEVEN, {"missing": False, "None": False, "empty": False, "7": False}),
    ("in", (), SEVEN, {"missing": False, "None": False, "empty": False, "7": False}),
    ("in", (None, "7"), SEVEN, {"missing": False, "None": False, "empty": False, "7": True}),
    ("in", ("", "7"), SEVEN, {"missing": False, "None": False, "empty": True, "7": True}),
    ("in", "$accessible_projects", ANONYMOUS, {"missing": False, "None": False, "empty": False, "p1": False}),
    ("in", "$accessible_projects", SEVEN, {"missing": False, "None": False, "empty": False, "p1": True}),
    # ne: UNCHANGED by the fix. Scalar ne is plain inequality with None as a
    # value, so a None expected value matches every field that is present
    # and no field that is absent; set-valued ne matches an absent field.
    ("ne", "$user_id", ANONYMOUS, {"missing": False, "None": False, "empty": True, "7": True}),
    ("ne", None, SEVEN, {"missing": False, "None": False, "empty": True, "7": True}),
    ("ne", "$user_id", SEVEN, {"missing": True, "None": True, "empty": True, "7": False}),
    ("ne", "", SEVEN, {"missing": True, "None": True, "empty": False, "7": True}),
    ("ne", "$accessible_projects", ANONYMOUS, {"missing": True, "None": True, "empty": True, "p1": True}),
    ("ne", "$accessible_projects", SEVEN, {"missing": True, "None": True, "empty": True, "p1": False}),
    # ordered: a missing/None/blank field against a number bound, or any
    # field against a None value, cannot be compared (UNKNOWN): an allow
    # does not match it, and a deny holds -- the one place effect changes
    # the answer (docs/dron-write-semantics.md S92). It used to be "no
    # match" for both, which let a deny refuse nothing.
    ("gte", "$user_id", ANONYMOUS, {"missing": "UNKNOWN", "None": "UNKNOWN", "empty": "UNKNOWN", "7": "UNKNOWN"}),
    ("gte", "7", SEVEN, {"missing": "UNKNOWN", "None": "UNKNOWN", "empty": "UNKNOWN", "7": True}),
]

_FIELD_STATES = {"missing": MISSING, "None": None, "empty": ""}


def _table_rows():
    for op, expected, subject, outcomes in COMPARISON_TABLE:
        for state, matches in outcomes.items():
            yield pytest.param(
                op, expected, subject, state, matches,
                id=f"{op}-{expected!r}-{'anon' if subject is ANONYMOUS else 'user7'}-{state}",
            )


@pytest.mark.parametrize("op, expected, subject, state, matches", list(_table_rows()))
def test_comparison_table(op, expected, subject, state, matches):
    """The whole None/missing/empty contract in one place. Only the three
    `eq`-against-None rows changed with the fix (their "missing" and "None"
    columns were True); every other row is pinned so that a planner built to
    mirror this engine has something to be wrong against. Each row is checked
    in both spellings an `eq` has, and through an allow rule AND a deny rule,
    because effect must not change what "matches" means -- except for an
    ordered condition that cannot be compared (UNKNOWN), where an allow does
    not match and a deny holds."""
    record = record_with("f", _FIELD_STATES.get(state, state))
    shapes = [{"op": op, "value": expected}] + ([expected] if op == "eq" else [])
    deny_matches = True if matches == "UNKNOWN" else matches
    matches = False if matches == "UNKNOWN" else matches

    for shape in shapes:
        assert permissions.record_matches_filter(record, {"f": shape}, subject) is matches

        allow = permissions.PermissionPolicy(
            access_mode="role_based",
            rules=(permissions.PermissionRule.allow("public", ["read"], collection="t", row_filter={"f": shape}),),
        )
        deny = permissions.PermissionPolicy(
            access_mode="role_based",
            rules=(
                permissions.PermissionRule.deny("public", ["read"], collection="t", row_filter={"f": shape}),
                permissions.PermissionRule.allow("public", ["read"], collection="t"),
            ),
        )
        assert permissions.check_permission(
            subject, "read", policy=allow, collection="t", record=record
        ).allowed is matches
        assert permissions.check_permission(
            subject, "read", policy=deny, collection="t", record=record
        ).allowed is (not deny_matches)


def test_ne_is_unchanged_and_is_not_the_negation_of_eq_for_a_null_value():
    """An open question left open on purpose, pinned so that closing it is a
    decision and not an accident. `eq` against a None value now never
    matches; `ne` against a None value is still plain inequality, which is
    False for a missing field. So for a missing column neither
    `{"owner_id": "$user_id"}` nor `{"owner_id": {"op": "ne", "value":
    "$user_id"}}` matches an anonymous visitor. Making `ne` the exact
    negation would turn that second answer to True -- which widens an allow
    rule, so it is not something a fail-closed fix gets to do in passing."""
    eq = {"owner_id": {"op": "eq", "value": "$user_id"}}
    ne = {"owner_id": {"op": "ne", "value": "$user_id"}}

    assert permissions.record_matches_filter({}, eq, ANONYMOUS) is False
    assert permissions.record_matches_filter({}, ne, ANONYMOUS) is False
    assert permissions.record_matches_filter({"owner_id": ""}, ne, ANONYMOUS) is True


# --- end to end: the collection's file really has no such column -------------

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {"effect": "allow", "principal": "registered", "actions": ["read", "update", "delete"],
         "collection": "invoices", "row_filter": {"customer_account_id": "$account_id"},
         "reason": "customers see their own invoices"},
        {"effect": "allow", "principal": "public", "actions": ["read", "update", "delete"],
         "collection": "drafts", "row_filter": {"owner_id": "$user_id"},
         "reason": "your own drafts"},
    ],
}


def serve(tmp_path, monkeypatch, *, invoices, drafts):
    data = tmp_path / "data"
    write_records(data, "invoices", invoices)
    write_records(data, "drafts", drafts)
    save_permission_policy(data, POLICY)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    return data


def api_key_headers(data, user_id):
    _, token = object_api_keys.create_api_key(user_id, "script", base_dir=data)
    return [("authorization", f"Bearer {token}"), ("content-type", "application/json")]


def stored_rows(collection):
    """What is really in the file, read past the permission layer."""
    return sorted(
        (record["id"], record["name"])
        for record in object_records.read_collection_records(
            collection, base_dir=object_server._data_dir()
        )
    )


def assert_nothing_is_reachable(collection, headers):
    """List, read, update and delete, compared in one assertion so that a
    failure shows every door that was open rather than only the first."""
    before = stored_rows(collection)
    assert [row[0] for row in before] == ["a", "b", "c"]

    list_status, _, listed = request(f"/collections/{collection}/records", headers=headers)
    get_status, _, _ = request(f"/collections/{collection}/records/a", headers=headers)
    put_status, _, _ = request(
        f"/collections/{collection}/records/a", method="PUT",
        body=json.dumps({"name": "changed"}).encode(), headers=headers,
    )
    delete_status, _, _ = request(
        f"/collections/{collection}/records/b", method="DELETE", headers=headers
    )

    assert {
        "list": (list_status, [record["id"] for record in listed.get("records", [])]),
        "get": get_status,
        "put": put_status,
        "delete": delete_status,
        "stored": stored_rows(collection),
    } == {
        "list": (200, []),
        "get": 404,  # a row it may not read answers like a missing one
        "put": 403,
        "delete": 403,
        "stored": before,
    }


def test_signed_in_user_with_no_account_reaches_no_invoice_when_the_file_has_no_account_column(
    tmp_path, monkeypatch
):
    """FAILED before the fix: the list returned all three invoices, GET was
    200, and DELETE removed the row. The file below is what a collection
    looks like before any record has been written with the column."""
    data = serve(
        tmp_path, monkeypatch,
        invoices="id\tname\na\tone\nb\ttwo\nc\tthree\n",
        drafts="id\tname\n",
    )

    assert_nothing_is_reachable("invoices", api_key_headers(data, "dan"))


def test_anonymous_visitor_reaches_no_draft_when_the_file_has_no_owner_column(tmp_path, monkeypatch):
    """FAILED before the fix, same three ways, with no credentials at all."""
    serve(
        tmp_path, monkeypatch,
        invoices="id\tname\n",
        drafts="id\tname\na\tone\nb\ttwo\nc\tthree\n",
    )

    assert_nothing_is_reachable("drafts", [("content-type", "application/json")])


def test_the_same_files_with_the_column_present_but_empty_were_always_refused(tmp_path, monkeypatch):
    """Passed before and after -- the control for the two tests above."""
    data = serve(
        tmp_path, monkeypatch,
        invoices="id\tname\tcustomer_account_id\na\tone\t\nb\ttwo\t\nc\tthree\t\n",
        drafts="id\tname\towner_id\na\tone\t\nb\ttwo\t\nc\tthree\t\n",
    )

    assert_nothing_is_reachable("invoices", api_key_headers(data, "dan"))
    assert_nothing_is_reachable("drafts", [("content-type", "application/json")])


def test_an_account_member_still_reaches_exactly_their_accounts_invoices(tmp_path, monkeypatch):
    """Passed before and after: the rule keeps doing what it was written to
    do once the variable resolves and the row carries the value."""
    data = serve(
        tmp_path, monkeypatch,
        invoices="id\tname\tcustomer_account_id\na\tone\tacme\nb\ttwo\tglobex\nc\tthree\t\n",
        drafts="id\tname\n",
    )
    object_identity.create_account({"account_id": "acme", "name": "Acme"}, base_dir=data)
    object_identity.create_user({"user_id": "ann", "account_id": "acme"}, base_dir=data)
    headers = api_key_headers(data, "ann")

    status, _, listed = request("/collections/invoices/records", headers=headers)
    assert status == 200, listed
    assert [record["id"] for record in listed["records"]] == ["a"]

    status, _, _ = request("/collections/invoices/records/a", headers=headers)
    assert status == 200
    status, _, _ = request("/collections/invoices/records/b", headers=headers)
    assert status == 404  # a hidden row answers like a missing one
    status, _, _ = request("/collections/invoices/records/c", headers=headers)
    assert status == 404  # a hidden row answers like a missing one

    status, _, updated = request(
        "/collections/invoices/records/a", method="PUT",
        body=json.dumps({"name": "renamed"}).encode(), headers=headers,
    )
    assert status == 200, updated
    assert updated["record"]["name"] == "renamed"
