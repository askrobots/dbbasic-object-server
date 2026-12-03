"""Comment moderation over the API, by role:moderator, on both comment
collections: app-thread's thread_comments and app-worker's profile_comments.

Both schemas named `role:moderator` as the editor of `status`, but no rule
let a moderator update somebody else's comment, so that field permission
could never be reached and nobody could move a comment's status over the
API. The packages now grant role:moderator update (and, on profile_comments,
read of every comment), and the schemas' field permissions make every other
client-writable field the author's and the admins' alone, so the update can
change status and nothing else.

Everything here goes through the real HTTP app with enforcement on
(scripts/try_package.Sandbox). Every Sandbox caller but `admin` is a user
calling with their own API key, so "the AI moderator" is simply a user who
holds the moderator role and has an API key and nothing else (never a
password, never a session): `bot` below.

What each caller can do, before and after (the rows the tests pin):

| caller | before | after |
|---|---|---|
| author | reads own comment and its status; cannot set status | unchanged |
| moderator, someone else's comment | thread: reads it, cannot update; profile: approved rows only | reads every comment and its status, moves status, nothing else |
| moderator, own comment | edits text, cannot set status | unchanged |
| other signed-in user / anonymous | published (approved) rows only, no status | unchanged |
| admin token | reads and writes rows, status hidden | unchanged |
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_access
import object_attention
import object_packages
import object_permission_store
import object_permissions
import object_records
from scripts.try_package import Sandbox, view_rows

PACKAGES = Path(object_packages.__file__).parent / "packages"
THREAD = "/collections/thread_comments/records"


def _seed(box, collection, **row):
    """A row as an in-process writer leaves it. Over the API nobody can
    create a comment in any state but the schema default (the author's
    status is read-only, the admin token's hidden), so a pending
    thread_comment only comes from a writer like this."""
    return object_records.create_collection_record(collection, row, base_dir=box.data_dir)


def _stored(box, collection, record_id):
    return object_records.get_collection_record(collection, record_id, base_dir=box.data_dir)


def _attention(package_id, attention_id, box, identity):
    manifest = json.loads((PACKAGES / package_id / "dbbasic-package.json").read_text())
    [entry] = [e for e in object_packages._normalize_attention(
        manifest["attention"], package_id=package_id) if e["id"] == attention_id]
    access = object_access.Access(identity, base_dir=box.data_dir)
    return object_attention.count(object_attention.declaration_from_source(entry),
                                  access, base_dir=box.data_dir)["count"]


def _without_moderator_writes(policy, collection):
    """The policy as it was before this change: no moderator update (and,
    for profile_comments, no moderator read) rule on `collection`."""
    return object_permissions.PermissionPolicy(
        access_mode=policy.access_mode,
        rules=tuple(r for r in policy.rules
                    if not (r.principal == "role:moderator" and r.collection == collection
                            and ("update" in r.actions or collection == "profile_comments"))),
        roles=policy.roles, user_roles=policy.user_roles, admin_roles=policy.admin_roles)


def _decisions(policy, subject, collection, rows):
    return [(row["id"], action, object_permissions.check_permission(
                subject, action, policy=policy, collection=collection, record=row).allowed)
            for row in rows for action in ("read", "update", "delete")]


# =============================================================================
# thread_comments (app-thread)
# =============================================================================

@pytest.fixture()
def thread():
    with Sandbox(["app-thread"]) as box:
        box.add_user("ann")                         # the author
        box.add_user("bob")                         # signed in, no role
        box.add_user("mo", roles=["moderator"])     # a person who moderates
        box.add_user("bot", roles=["moderator"])    # an AI agent: a key and the role
        common = {"parent_collection": "notes", "parent_id": "n1"}
        _seed(box, "thread_comments", id="c-pub", body="hello", owner_id="ann",
              status="published", **common)
        _seed(box, "thread_comments", id="c-wait", body="please approve", owner_id="ann",
              status="pending", **common)
        _seed(box, "thread_comments", id="c-wait2", body="me too", owner_id="ann",
              status="pending", **common)
        _seed(box, "thread_comments", id="c-mine", body="mo's own", owner_id="mo",
              status="pending", **common)
        yield box


def test_a_moderator_lists_the_pending_queue_with_status(thread):
    status, body = thread.call("mo", "GET", f"{THREAD}?status=pending")
    assert status == 200, body
    rows = {r["id"]: r for r in body["records"]}
    assert set(rows) == {"c-wait", "c-wait2", "c-mine"}
    assert {r["status"] for r in rows.values()} == {"pending"}
    assert rows["c-wait"]["body"] == "please approve"


def test_a_moderator_approves_and_rejects_someone_elses_comment(thread):
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-wait", {"status": "published"})
    assert status == 200, body
    assert body["record"]["status"] == "published"
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-wait2", {"status": "removed"})
    assert status == 200, body
    # Others now see the approved one and not the rejected one.
    status, body = thread.call("bob", "GET", THREAD)
    assert sorted(r["id"] for r in body["records"]) == ["c-pub", "c-wait"]
    # The author still sees their rejected comment, and that it was removed.
    status, body = thread.call("ann", "GET", f"{THREAD}/c-wait2")
    assert (status, body["record"]["status"]) == (200, "removed")


def test_the_moves_a_moderator_may_make_are_the_declared_ones(thread):
    # un-approving is declared: published -> flagged -> published, -> removed
    assert thread.call("mo", "PUT", f"{THREAD}/c-pub", {"status": "flagged"})[0] == 200
    assert thread.call("mo", "PUT", f"{THREAD}/c-pub", {"status": "published"})[0] == 200
    assert thread.call("mo", "PUT", f"{THREAD}/c-pub", {"status": "removed"})[0] == 200
    # removed is terminal, and nothing goes back to pending
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-pub", {"status": "published"})
    assert status == 400, body
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-wait", {"status": "flagged"})
    assert status == 200
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-wait", {"status": "pending"})
    assert status == 400, body
    assert _stored(thread, "thread_comments", "c-wait")["status"] == "flagged"


@pytest.mark.parametrize("change", [
    {"body": "rewritten by a moderator"},
    {"author_name": "Someone Else"},
    {"parent_collection": "tasks"},
    {"parent_id": "n2"},
    {"reply_to_id": "c-pub"},
    {"owner_id": "mo"},
    {"status": "published", "body": "approved, and also rewritten"},
])
def test_a_moderator_cannot_change_anything_but_status(thread, change):
    before = _stored(thread, "thread_comments", "c-wait")
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-wait", change)
    assert status == 403, body
    assert _stored(thread, "thread_comments", "c-wait") == before


def test_a_moderator_cannot_delete_someone_elses_comment(thread):
    status, _ = thread.call("mo", "DELETE", f"{THREAD}/c-wait")
    assert status in (403, 404)
    assert _stored(thread, "thread_comments", "c-wait")["status"] == "pending"


def test_a_moderator_cannot_approve_their_own_comment(thread):
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-mine", {"status": "published"})
    assert status == 403 and body["denied_fields"] == ["status"]
    assert _stored(thread, "thread_comments", "c-mine")["status"] == "pending"
    # ... and still writes and edits their own comments like anyone else.
    status, body = thread.call("mo", "PUT", f"{THREAD}/c-mine", {"body": "mo's own, edited"})
    assert status == 200, body
    status, body = thread.call("mo", "POST", THREAD,
                               {"parent_collection": "notes", "parent_id": "n1", "body": "new"})
    assert status == 201, body


def test_an_ai_agent_with_only_an_api_key_and_the_role_moderates(thread):
    status, body = thread.call("bot", "GET", f"{THREAD}?status=pending")
    assert status == 200
    assert sorted(r["id"] for r in body["records"]) == ["c-mine", "c-wait", "c-wait2"]
    assert thread.call("bot", "PUT", f"{THREAD}/c-wait", {"status": "published"})[0] == 200
    assert thread.call("bot", "PUT", f"{THREAD}/c-wait2", {"status": "removed"})[0] == 200
    # c-mine is mo's, not bot's: another moderator may decide it.
    assert thread.call("bot", "PUT", f"{THREAD}/c-mine", {"status": "published"})[0] == 200
    status, body = thread.call("bot", "PUT", f"{THREAD}/c-pub", {"body": "spam link"})
    assert status == 403 and body["denied_fields"] == ["body"]


def test_the_author_another_user_and_a_visitor_cannot_set_status(thread):
    status, body = thread.call("ann", "PUT", f"{THREAD}/c-wait", {"status": "published"})
    assert status == 403 and body["denied_fields"] == ["status"]
    assert thread.call("ann", "PUT", f"{THREAD}/c-wait", {"body": "fixed typo"})[0] == 200
    # 403 on a row bob cannot read is what it was before (the update path does
    # not answer an unreadable row as missing); only the status refusal matters.
    assert thread.call("bob", "PUT", f"{THREAD}/c-wait", {"status": "published"})[0] == 403
    assert thread.call("bob", "PUT", f"{THREAD}/c-pub", {"status": "removed"})[0] == 403
    assert thread.call(None, "PUT", f"{THREAD}/c-pub", {"status": "removed"})[0] in (401, 403)
    assert _stored(thread, "thread_comments", "c-wait")["status"] == "pending"
    assert _stored(thread, "thread_comments", "c-pub")["status"] == "published"


def test_what_the_author_another_user_and_a_visitor_read_is_unchanged(thread):
    status, body = thread.call("ann", "GET", THREAD)
    assert sorted((r["id"], r["status"]) for r in body["records"]) == [
        ("c-pub", "published"), ("c-wait", "pending"), ("c-wait2", "pending")]
    status, body = thread.call("bob", "GET", THREAD)
    assert [r["id"] for r in body["records"]] == ["c-pub"]
    assert "status" not in body["records"][0] and "owner_id" not in body["records"][0]
    assert thread.call(None, "GET", THREAD)[0] in (401, 403)


def test_the_admin_token_is_unchanged(thread):
    """It reads every row with status hidden (status names the author and
    moderators only), cannot set status, and still edits the text."""
    status, body = thread.call("admin", "GET", f"{THREAD}/c-wait")
    assert status == 200 and "status" not in body["record"]
    status, body = thread.call("admin", "PUT", f"{THREAD}/c-wait", {"status": "published"})
    assert status == 403 and body["denied_fields"] == ["status"]
    status, body = thread.call("admin", "PUT", f"{THREAD}/c-wait", {"body": "edited by staff"})
    assert status == 200, body


def test_a_user_without_the_role_gains_nothing_from_the_new_rules(thread):
    policy = object_permission_store.load_policy(thread.data_dir)
    before = _without_moderator_writes(policy, "thread_comments")
    assert len(before.rules) == len(policy.rules) - 1
    rows = object_records.read_collection_records("thread_comments", base_dir=thread.data_dir)
    for user_id in ("ann", "bob"):
        subject = object_permissions.PermissionSubject(user_id=user_id)
        assert _decisions(policy, subject, "thread_comments", rows) == \
            _decisions(before, subject, "thread_comments", rows)
    anonymous = object_permissions.PermissionSubject()
    assert _decisions(policy, anonymous, "thread_comments", rows) == \
        _decisions(before, anonymous, "thread_comments", rows)


def test_moderators_have_an_attention_count_of_other_peoples_pending_comments(thread):
    count = lambda identity: _attention("app-thread", "thread_comments_to_moderate",
                                        thread, identity)
    assert count({"user_id": "mo", "roles": ["moderator"]}) == 2     # not c-mine
    assert count({"user_id": "bot", "roles": ["moderator"]}) == 3    # c-mine is mo's
    assert count({"user_id": "ann"}) == 0                             # her own are not a queue
    assert count({"user_id": "bob"}) == 0
    thread.call("mo", "PUT", f"{THREAD}/c-wait", {"status": "published"})
    assert count({"user_id": "mo", "roles": ["moderator"]}) == 1



def test_the_count_opens_a_page_listing_the_pending_queue(thread):
    manifest = json.loads((PACKAGES / "app-thread" / "dbbasic-package.json").read_text())
    [entry] = manifest["attention"]
    assert entry["path"] == "/comments/pending"
    lines = view_rows(thread, "mo", entry["path"])
    assert lines[1].startswith("  list thread_comments as mo: 3 row(s)"), lines
    assert sorted(line.strip() for line in lines[2:]) == ["me too", "mo's own", "please approve"]
    # Without the role the page shows nothing: status is not a field the
    # author, another user or a visitor may filter on, so the list is refused
    # (the page says "Not available"). The admin token sees the list, as it
    # reads every comment over the API.
    for who in ("ann", "bob", "anon"):
        assert "Not available" in view_rows(thread, who, entry["path"])[1], who
    assert view_rows(thread, "admin", entry["path"])[1].startswith(
        "  list thread_comments as admin: 3 row(s)")
