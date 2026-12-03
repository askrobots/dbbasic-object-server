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

# =============================================================================
# profile_comments (app-worker)
# =============================================================================

GUESTBOOK = "/collections/profile_comments/records"


@pytest.fixture()
def guestbook():
    with Sandbox(["app-worker"]) as box:
        box.add_user("ann")
        box.add_user("bob")
        box.add_user("mo", roles=["moderator"])
        box.add_user("bot", roles=["moderator"])
        status, body = box.call("admin", "POST", "/collections/profiles/records",
                                {"owner_id": "pat", "display_name": "Pat", "slug": "pat"})
        assert status == 201, body
        box.profile_id = body["record"]["id"]
        box.ids = {}
        # Every comment lands pending, over the API, as its author wrote it.
        for name, author, text in (("wait", "ann", "please approve"),
                                   ("wait2", "ann", "me too"),
                                   ("mine", "mo", "mo's own")):
            status, body = box.call(author, "POST", GUESTBOOK,
                                    {"profile_id": box.profile_id, "content": text})
            assert status == 201 and body["record"]["status"] == "pending", body
            box.ids[name] = body["record"]["id"]
        yield box


def _path(box, name):
    return f"{GUESTBOOK}/{box.ids[name]}"


def _row(box, name):
    return _stored(box, "profile_comments", box.ids[name])


def test_a_moderator_lists_the_pending_guestbook_queue(guestbook):
    status, body = guestbook.call("mo", "GET", f"{GUESTBOOK}?status=pending")
    assert status == 200, body
    rows = {r["id"]: r for r in body["records"]}
    assert set(rows) == set(guestbook.ids.values())
    assert {r["status"] for r in rows.values()} == {"pending"}


def test_a_moderator_approves_and_rejects_someone_elses_guestbook_comment(guestbook):
    status, body = guestbook.call("mo", "PUT", _path(guestbook, "wait"), {"status": "approved"})
    assert status == 200, body
    assert body["record"]["status"] == "approved"
    status, body = guestbook.call("mo", "PUT", _path(guestbook, "wait2"), {"status": "rejected"})
    assert status == 200, body
    for who in ("bob", None):
        status, body = guestbook.call(who, "GET", GUESTBOOK)
        assert [r["id"] for r in body["records"]] == [guestbook.ids["wait"]]
    status, body = guestbook.call("ann", "GET", _path(guestbook, "wait2"))
    assert (status, body["record"]["status"]) == (200, "rejected")


def test_the_guestbook_moves_a_moderator_may_make_are_the_declared_ones(guestbook):
    path = _path(guestbook, "wait")
    assert guestbook.call("mo", "PUT", path, {"status": "approved"})[0] == 200
    # un-approving is declared, to rejected; rejected is final; nothing returns to pending
    assert guestbook.call("mo", "PUT", path, {"status": "pending"})[0] == 400
    assert guestbook.call("mo", "PUT", path, {"status": "rejected"})[0] == 200
    assert guestbook.call("mo", "PUT", path, {"status": "approved"})[0] == 400
    assert _row(guestbook, "wait")["status"] == "rejected"


@pytest.mark.parametrize("change", [
    {"content": "rewritten by a moderator"},
    {"author_name": "Someone Else"},
    {"author_url": "https://example.test/spam"},
    {"author_email": "x@example.test"},
    {"profile_id": "another-profile"},
    {"owner_id": "mo"},
    {"owner_id": "bob"},
    {"status": "approved", "content": "approved, and also rewritten"},
])
def test_a_moderator_cannot_change_anything_but_status_on_the_guestbook(guestbook, change):
    before = _row(guestbook, "wait")
    status, body = guestbook.call("mo", "PUT", _path(guestbook, "wait"), change)
    assert status == 403, body
    assert _row(guestbook, "wait") == before


def test_a_moderator_cannot_delete_someone_elses_guestbook_comment(guestbook):
    assert guestbook.call("mo", "DELETE", _path(guestbook, "wait"))[0] in (403, 404)
    assert _row(guestbook, "wait")["status"] == "pending"


def test_a_moderator_cannot_approve_their_own_guestbook_comment(guestbook):
    for target in ("approved", "rejected"):
        status, body = guestbook.call("mo", "PUT", _path(guestbook, "mine"), {"status": target})
        assert status == 403 and body["denied_fields"] == ["status"]
    assert _row(guestbook, "mine")["status"] == "pending"
    status, body = guestbook.call("mo", "PUT", _path(guestbook, "mine"), {"content": "edited"})
    assert status == 200, body


def test_an_ai_agent_with_only_an_api_key_and_the_role_moderates_the_guestbook(guestbook):
    status, body = guestbook.call("bot", "GET", f"{GUESTBOOK}?status=pending")
    assert status == 200 and len(body["records"]) == 3
    assert guestbook.call("bot", "PUT", _path(guestbook, "wait"), {"status": "approved"})[0] == 200
    assert guestbook.call("bot", "PUT", _path(guestbook, "wait2"), {"status": "rejected"})[0] == 200
    assert guestbook.call("bot", "PUT", _path(guestbook, "mine"), {"status": "approved"})[0] == 200
    status, body = guestbook.call("bot", "PUT", _path(guestbook, "wait"), {"content": "spam"})
    assert status == 403 and body["denied_fields"] == ["content"]


def test_the_author_another_user_and_a_visitor_cannot_set_guestbook_status(guestbook):
    path = _path(guestbook, "wait")
    status, body = guestbook.call("ann", "PUT", path, {"status": "approved"})
    assert status == 403 and body["denied_fields"] == ["status"]
    assert guestbook.call("ann", "PUT", path, {"content": "fixed typo"})[0] == 200
    assert guestbook.call("bob", "PUT", path, {"status": "approved"})[0] == 403
    assert guestbook.call(None, "PUT", path, {"status": "approved"})[0] in (401, 403)
    assert _row(guestbook, "wait")["status"] == "pending"


def test_what_the_author_another_user_and_a_visitor_read_on_the_guestbook_is_unchanged(guestbook):
    status, body = guestbook.call("ann", "GET", GUESTBOOK)
    assert sorted(r["status"] for r in body["records"]) == ["pending", "pending"]
    for who in ("bob", None):
        status, body = guestbook.call(who, "GET", GUESTBOOK)
        assert (status, body["records"]) == (200, [])
        assert guestbook.call(who, "GET", _path(guestbook, "wait"))[0] == 404


def test_the_admin_token_is_unchanged_on_the_guestbook(guestbook):
    status, body = guestbook.call("admin", "GET", _path(guestbook, "wait"))
    assert status == 200 and "status" not in body["record"]
    status, body = guestbook.call("admin", "PUT", _path(guestbook, "wait"), {"status": "approved"})
    assert status == 403 and body["denied_fields"] == ["status"]
    status, body = guestbook.call("admin", "PUT", _path(guestbook, "wait"), {"content": "staff edit"})
    assert status == 200, body


def test_a_user_without_the_role_gains_nothing_from_the_new_guestbook_rules(guestbook):
    policy = object_permission_store.load_policy(guestbook.data_dir)
    before = _without_moderator_writes(policy, "profile_comments")
    assert len(before.rules) == len(policy.rules) - 2
    rows = object_records.read_collection_records("profile_comments", base_dir=guestbook.data_dir)
    for subject in (object_permissions.PermissionSubject(user_id="ann"),
                    object_permissions.PermissionSubject(user_id="bob"),
                    object_permissions.PermissionSubject()):
        assert _decisions(policy, subject, "profile_comments", rows) == \
            _decisions(before, subject, "profile_comments", rows)


def test_moderators_have_an_attention_count_of_other_peoples_pending_guestbook_comments(guestbook):
    count = lambda identity: _attention("app-worker", "profile_comments_to_moderate",
                                        guestbook, identity)
    assert count({"user_id": "mo", "roles": ["moderator"]}) == 2
    assert count({"user_id": "bot", "roles": ["moderator"]}) == 3
    assert count({"user_id": "ann"}) == 0
    assert count({"user_id": "bob"}) == 0
    guestbook.call("mo", "PUT", _path(guestbook, "wait"), {"status": "approved"})
    assert count({"user_id": "mo", "roles": ["moderator"]}) == 1



def test_the_guestbook_count_opens_a_page_listing_the_pending_queue(guestbook):
    manifest = json.loads((PACKAGES / "app-worker" / "dbbasic-package.json").read_text())
    [entry] = manifest["attention"]
    assert entry["path"] == "/guestbook/pending"
    lines = view_rows(guestbook, "mo", entry["path"])
    assert lines[1].startswith("  list profile_comments as mo: 3 row(s)"), lines
    for who in ("ann", "bob", "anon"):
        assert "Not available" in view_rows(guestbook, who, entry["path"])[1], who

# =============================================================================
# Upgrading a box that has the previous version of either package
# =============================================================================

# The commenters' rule's reason as app-worker 0.1.x shipped it. The installer
# matches rules on everything but `reason` (object_packages._rule_merge_key),
# so the rule's new reason is not a different rule: no retraction, no second
# copy, and an upgraded box keeps this text until someone edits it.
OLD_WORKER_REASON = (
    "v1 guestbook posting is signed-in only (see schemas/profile_comments.json and "
    "dbbasic-package.json for the deferred anonymous path); a commenter manages their own "
    "comment, including its own pending/approved/rejected moves via the schema's guarded "
    "transitions -- this is the same cross-user moderation gap app-forum documents: the "
    "PROFILE owner cannot moderate someone ELSE's comment through this rule, only the "
    "commenter can move their own")

NEW_RULES = {"app-thread": ("thread_comments", {("role:moderator", ("update",))}),
             "app-worker": ("profile_comments", {("role:moderator", ("read",)),
                                                 ("role:moderator", ("update",))})}


def _previous_version(package_id, root):
    """The package as its previous version shipped its rules: copied, with the
    moderator rules, the attention count and the app-nav dependency taken out
    and the commenters' old reason put back."""
    import shutil
    shutil.copytree(PACKAGES / package_id, root / package_id)
    collection, added = NEW_RULES[package_id]
    rules_path = root / package_id / "permissions" / "rules.json"
    payload = json.loads(rules_path.read_text())
    payload["rules"] = [r for r in payload["rules"]
                        if (r["principal"], tuple(r["actions"])) not in added
                        or r.get("collection") != collection]
    for rule in payload["rules"]:
        if (package_id == "app-worker" and rule["principal"] == "registered"
                and rule.get("collection") == "profile_comments"):
            rule["reason"] = OLD_WORKER_REASON
    rules_path.write_text(json.dumps(payload))
    manifest_path = root / package_id / "dbbasic-package.json"
    manifest = json.loads(manifest_path.read_text())
    manifest.pop("attention")
    manifest["dependencies"] = []
    manifest_path.write_text(json.dumps(manifest))


def _key(rule):
    return object_packages._rule_merge_key(rule)


@pytest.mark.parametrize("package_id", sorted(NEW_RULES))
@pytest.mark.parametrize("recorded_baseline", [True, False])
def test_reinstalling_over_the_previous_version_leaves_each_rule_once(
        package_id, recorded_baseline, tmp_path):
    old_root, data, objects = tmp_path / "old", tmp_path / "data", tmp_path / "objects"
    objects.mkdir()
    _previous_version(package_id, old_root)
    object_packages.install_package(package_id, root=old_root, base_dir=data,
                                    object_roots=[objects])
    if not recorded_baseline:      # a box from before baselines recorded rules
        import object_package_baselines
        path = object_package_baselines.baseline_path(package_id, base_dir=data)
        baseline = json.loads(path.read_text())
        baseline.pop("permissions", None)
        path.write_text(json.dumps(baseline))
    collection, added = NEW_RULES[package_id]
    live = object_permission_store.load_policy(data).rules
    assert not [r for r in live if (r.principal, tuple(sorted(r.actions))) in added
                and r.collection == collection]

    for _ in range(2):             # the upgrade, then a reinstall of the same version
        result = object_packages.install_package(
            package_id, root=PACKAGES, base_dir=data, object_roots=[objects],
            allow_replace=True)
        assert result["permission_retractions"] == []

    live = object_permission_store.load_policy(data).rules
    mine = [r for r in live if r.package == package_id]
    assert len({_key(r) for r in mine}) == len(mine)                  # no duplicates
    shipped_rules = json.loads(
        (PACKAGES / package_id / "permissions" / "rules.json").read_text())["rules"]
    assert sorted(_key(object_permissions.rule_from_dict(r)) for r in shipped_rules) == \
        sorted(_key(r) for r in mine)                                 # nothing left over
    assert {(r.principal, tuple(sorted(r.actions))) for r in mine
            if r.collection == collection} >= added
    if package_id == "app-worker":
        [commenters] = [r for r in mine if r.principal == "registered"
                        and r.collection == "profile_comments"]
        assert commenters.reason == OLD_WORKER_REASON
