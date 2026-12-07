"""An `owner` allow rule works through the record API (DRON A5's prerequisite).

The record API asks a collection-level question before it looks a row up
(a list, a search, a /ws subscribe, the pre-lookup PUT / DELETE gate). It
has no record, and the `owner` principal needs one, so an allow rule for
`owner` never matched there: the API answered 403 to the very owners the
rule was written for -- a list of their own notes, a PUT to their own note
-- while the same rule asked per row said yes (AskRobots 7ff96d81, A5:
"an `owner` rule currently answers 403 at collection level (reproduced)").

Now the collection-level question lets a signed-in subject through on such
a rule, as it does for a rule filtered on `{"owner_id": "$user_id"}`, and
the per-row check decides each row: it defers, it never grants. Both
combining modes, since the bug was in both; no shipped rule names `owner`,
so a stock box answers nothing differently.
"""

from __future__ import annotations

import json

import pytest

import object_access
import object_api_keys
import object_identity
import object_permissions as permissions
import object_server
from object_permissions import PermissionPolicy, PermissionRule, PermissionSubject
from test_object_server import TEST_ADMIN_TOKEN, request, save_permission_policy, write_records

ANN = PermissionSubject(user_id="ann")
BOB = PermissionSubject(user_id="bob")
ANON = PermissionSubject.anonymous()

OWN_NOTES = PermissionRule.allow("owner", ["read", "update", "delete"], collection="notes",
                                 reason="a person keeps their own notes")
ANNS = {"id": "n1", "owner_id": "ann", "content": "ann's"}
BOBS = {"id": "n2", "owner_id": "bob", "content": "bob's"}


def _policy(*rules, combining=None):
    return PermissionPolicy(access_mode="role_based", rules=tuple(rules), combining=combining)


MODES = [None, "dron-1"]


# =============================================================================
# The engine
# =============================================================================

@pytest.mark.parametrize("combining", MODES)
@pytest.mark.parametrize("action", ["read", "update", "delete"])
def test_the_collection_question_lets_a_signed_in_subject_through_an_owner_rule(combining, action):
    decision = permissions.check_permission(ANN, action, policy=_policy(OWN_NOTES, combining=combining),
                                            collection="notes")
    assert decision.allowed, decision
    assert decision.reason == "a person keeps their own notes"


@pytest.mark.parametrize("combining", MODES)
def test_the_row_then_decides_and_another_persons_row_is_refused(combining):
    active = _policy(OWN_NOTES, combining=combining)
    for action in ("read", "update", "delete"):
        assert permissions.check_permission(ANN, action, policy=active, collection="notes",
                                            record=ANNS).allowed
        assert not permissions.check_permission(ANN, action, policy=active, collection="notes",
                                                record=BOBS).allowed


@pytest.mark.parametrize("combining", MODES)
def test_it_never_reaches_an_anonymous_subject_a_create_or_an_object(combining):
    """An anonymous subject owns nothing. A create is decided on the row as
    sent, so a record-less create question (app-counter's "may approve")
    must not start saying yes. An object question is not a collection's."""
    rule = PermissionRule.allow("owner", ["read", "create", "execute"], collection="notes")
    active = _policy(rule, combining=combining)
    assert not permissions.check_permission(ANON, "read", policy=active, collection="notes").allowed
    assert not permissions.check_permission(ANN, "create", policy=active, collection="notes").allowed
    assert not permissions.check_permission(ANN, "execute", policy=active, object_id="obj1").allowed
    wide = _policy(PermissionRule.allow("owner", ["read"]), combining=combining)
    assert not permissions.check_permission(ANN, "read", policy=wide).allowed  # no collection


@pytest.mark.parametrize("combining", MODES)
def test_a_deny_for_owner_still_waits_for_the_row(combining):
    """Only an allow defers. A deny for `owner` asked with no record still
    matches nobody (a refusal at collection level would refuse the list of
    everybody who owns nothing it names)."""
    deny = PermissionRule.deny("owner", ["read"], collection="notes", reason="no")
    active = _policy(deny, PermissionRule.allow("registered", ["read"], collection="notes"),
                     combining=combining)
    assert permissions.check_permission(ANN, "read", policy=active, collection="notes").allowed
    assert not permissions.check_permission(ANN, "read", policy=active, collection="notes",
                                            record=ANNS).allowed


def test_the_trace_says_the_row_decides():
    evaluation = permissions.evaluate_permission(ANN, "read", policy=_policy(OWN_NOTES), collection="notes")
    allow = next(step for step in evaluation.trace.steps if step.step == "allow")
    assert allow.outcome == "allowed" and "each row is decided on its own" in allow.detail


def test_object_access_answers_the_collection_question_like_a_filtered_rule(tmp_path):
    """`Access.can(action, collection, None)` is "allowed, subject to the
    row" for a filtered rule; an owner rule now reads the same."""
    save_permission_policy(tmp_path, permissions.policy_to_dict(_policy(OWN_NOTES)))
    ann = object_access.Access({"user_id": "ann"}, base_dir=tmp_path)
    assert ann.can("read", "notes", None)
    assert ann.can("update", "notes", ANNS) and not ann.can("update", "notes", BOBS)
    assert ann.visible("notes", [ANNS, BOBS]) == [ANNS]


# =============================================================================
# Through the record API, enforcement on
# =============================================================================

def make_box(tmp_path, monkeypatch, policy, *, users=("ann", "bob")):
    """A box with a `notes` collection (ann and bob own one note each) and
    the given policy, enforcement on. Returns (data dir, {user: headers})."""
    data = tmp_path / "data"
    schema = data / "schemas" / "notes.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(json.dumps({"name": "notes", "fields": [
        {"name": "id"}, {"name": "content"}, {"name": "owner_id"}]}))
    write_records(data, "notes", "id\tcontent\towner_id\nn1\tann's\tann\nn2\tbob's\tbob\n")
    save_permission_policy(data, policy)
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    headers = {"admin": [("authorization", f"Token {TEST_ADMIN_TOKEN}")]}
    for user in users:
        object_identity.create_user({"user_id": user, "roles": []}, base_dir=data)
        _, token = object_api_keys.create_api_key(user, "test", base_dir=data)
        headers[user] = [("authorization", f"Bearer {token}"), ("content-type", "application/json")]
    return data, headers


def _put(path, payload, headers):
    status, _, body = request(path, method="PUT", body=json.dumps(payload).encode(), headers=headers)
    return status, body


@pytest.fixture
def box(tmp_path, monkeypatch):
    return make_box(tmp_path, monkeypatch, permissions.policy_to_dict(_policy(OWN_NOTES)))


def test_an_owner_lists_their_own_notes_and_only_theirs(box):
    _data, headers = box
    status, _, body = request("/collections/notes/records", headers=headers["ann"])
    assert status == 200, body
    assert [row["id"] for row in body["records"]] == ["n1"]


def test_an_owner_reads_and_updates_their_own_note_through_the_api(box):
    _data, headers = box
    status, _, body = request("/collections/notes/records/n1", headers=headers["ann"])
    assert status == 200 and body["record"]["content"] == "ann's", body
    status, body = _put("/collections/notes/records/n1", {"content": "edited"}, headers["ann"])
    assert status == 200, body


def test_another_persons_note_is_still_refused(box):
    data, headers = box
    status, _, _body = request("/collections/notes/records/n2", headers=headers["ann"])
    assert status == 404
    status, body = _put("/collections/notes/records/n2", {"content": "forged"}, headers["ann"])
    assert status in (403, 404), body
    status, _, _body = request("/collections/notes/records/n2", method="DELETE", headers=headers["ann"])
    assert status in (403, 404)
    status, _, body = request("/collections/notes/records/n2", headers=headers["bob"])
    assert body["record"]["content"] == "bob's"


def test_an_anonymous_caller_is_refused_before_any_row(box):
    status, _, _body = request("/collections/notes/records")
    assert status in (401, 403)
