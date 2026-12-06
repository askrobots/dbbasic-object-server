"""A require rule holds on every path that reads or writes rows, through the real app.

A list, a search and a /ws subscribe ask the engine a question with no
record, where a filtered require (like a filtered deny) waits for the row.
They are safe only because each then asks again for every row before it
shows one; nothing applies the row filter an allow hands back
(docs/permissions-model.md, "Require rules and reads"). These tests hold
that, end to end through the HTTP app, for every read path that applies a
permission filter -- the list (with and without the row-filter index, with a
field filter, and its counts), a single GET, search, realtime pushes, the
write gates and write answers -- and for what objects that read storage
directly ask (object_access) and the helpers that sort rules by effect.

The fence under test is the reproduced hole: `registered` may read and
write every widget, and a require says a row's account_id must be the
caller's. Zed is signed in with no account.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

import object_access
import object_api_keys
import object_corrections
import object_identity
import object_permissions
import object_realtime
import object_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dron_loader_refusals import _write_package  # noqa: E402

from scripts.try_package import Sandbox  # noqa: E402

RECORDS = "/collections/widgets/records"
SCHEMA = {"name": "widgets",
          "fields": [{"name": "id"}, {"name": "note"}, {"name": "account_id"}, {"name": "owner_id"}],
          "search": {"fields": ["note"]}}

ALLOW = {"effect": "allow", "principal": "registered", "actions": ["read", "create", "update", "delete"],
         "collection": "widgets", "reason": "every signed-in user"}
DENY_FENCE = {"effect": "deny", "principal": "registered", "actions": ["read"], "collection": "widgets",
              "row_filter": {"account_id": {"op": "ne", "value": "$account_id"}}, "reason": "the old fence"}
REQUIRE = {"effect": "require", "principal": "registered", "actions": ["read", "create", "update", "delete"],
           "collection": "widgets", "row_filter": {"account_id": "$account_id"}, "reason": "own account only"}

SEED = [
    {"id": "w-acme", "note": "shared word", "account_id": "acme", "owner_id": "ann"},
    {"id": "w-globex", "note": "shared word", "account_id": "globex", "owner_id": "bob"},
    {"id": "w-none", "note": "shared word", "owner_id": "zed"},
    {"id": "w-blank", "note": "shared word", "account_id": "", "owner_id": "zed"},
]


def _box(tmp_path, seed):
    packages = tmp_path / "packages"
    _write_package(packages, schema=SCHEMA, rules={"rules": [ALLOW]})
    sandbox = Sandbox(["widgets"], packages_dir=packages)
    sandbox.__enter__()
    for account in ("acme", "globex"):
        object_identity.create_account({"account_id": account, "name": account}, base_dir=sandbox.data_dir)
    for user, account in (("ann", "acme"), ("bob", "globex")):
        object_identity.create_user({"user_id": user, "account_id": account}, base_dir=sandbox.data_dir)
        sandbox.tokens[user] = object_identity_key(sandbox, user)
    sandbox.add_user("zed")
    sandbox.add_user("root", roles=["admin"])
    for row in seed:
        status, body = sandbox.call("admin", "POST", RECORDS, row)
        assert status == 201, body
    return sandbox


@pytest.fixture
def box(tmp_path):
    sandbox = _box(tmp_path, SEED)
    try:
        yield sandbox
    finally:
        sandbox.__exit__(None, None, None)


def object_identity_key(sandbox, user):
    _, token = object_api_keys.create_api_key(user, "try", base_dir=sandbox.data_dir)
    return token


def _set_policy(box, *rules):
    status, body = box.call("admin", "PUT", "/permissions/policy",
                            {"policy": {"access_mode": "role_based", "rules": list(rules)}})
    assert status == 200, body


def _ids(box, user, path=RECORDS):
    status, body = box.call(user, "GET", path)
    assert status == 200, body
    return sorted(record["id"] for record in body["records"])


# --- the list route ----------------------------------------------------------------

def test_the_hole_through_the_list_route_and_the_require_that_closes_it(tmp_path):
    """The deny fence leaks while the records file has no account_id column
    at all (a column exists only once some row was written with it): the
    first rows of a new tenant-fenced collection are all readable by anyone
    signed in without an account."""
    sandbox = _box(tmp_path, [{"id": "w-early", "note": "before accounts", "owner_id": "bob"}])
    try:
        _set_policy(sandbox, ALLOW, DENY_FENCE)
        assert _ids(sandbox, "zed") == ["w-early"], "the deny fence lets a user with no account read it"
        _set_policy(sandbox, ALLOW, REQUIRE)
        assert _ids(sandbox, "zed") == []
        assert _ids(sandbox, "ann") == []
        assert _ids(sandbox, "root") == ["w-early"]
    finally:
        sandbox.__exit__(None, None, None)


def test_with_the_column_present_a_require_still_fences_blank_rows(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert _ids(box, "zed") == []
    assert _ids(box, "ann") == ["w-acme"]
    assert _ids(box, "bob") == ["w-globex"]
    # A fence written with ne, the operator the deny fence used: a row with
    # no account_id, or a blank one, is outside it, not "not globex".
    _set_policy(box, ALLOW, {**REQUIRE, "row_filter": {"account_id": {"op": "ne", "value": "globex"}},
                             "reason": "no globex rows"})
    assert _ids(box, "zed") == ["w-acme"]
    assert _ids(box, "ann") == ["w-acme"]


@pytest.mark.parametrize("mode", ["off", "on", "shadow"])
def test_the_list_never_returns_a_required_out_row_whatever_the_row_filter_index(box, monkeypatch, mode):
    monkeypatch.setenv(object_server.ROW_FILTER_INDEX_ENV, mode)
    _set_policy(box, ALLOW, REQUIRE)
    for user, expected in (("zed", []), ("ann", ["w-acme"]), ("bob", ["w-globex"])):
        status, body = box.call(user, "GET", RECORDS)
        assert status == 200
        assert sorted(r["id"] for r in body["records"]) == expected
        assert (body["total"], body["has_more"]) == (len(expected), False), "the count is over the rows shown"


def test_a_field_filter_and_paging_cannot_reach_a_required_out_row(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert _ids(box, "ann", f"{RECORDS}?note=shared%20word") == ["w-acme"]
    assert _ids(box, "zed", f"{RECORDS}?owner_id=zed") == []
    assert _ids(box, "ann", f"{RECORDS}?limit=1&offset=0") == ["w-acme"]


def test_the_admin_role_and_the_admin_token_still_see_every_row(box):
    _set_policy(box, ALLOW, REQUIRE)
    every = sorted(row["id"] for row in SEED)
    assert _ids(box, "root") == every
    assert _ids(box, "admin") == every


# --- single reads, search, realtime ------------------------------------------------

def test_a_single_get_of_a_required_out_row_answers_404_like_a_missing_one(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert box.call("zed", "GET", f"{RECORDS}/w-none")[0] == 404
    assert box.call("ann", "GET", f"{RECORDS}/w-globex")[0] == 404
    assert box.call("ann", "GET", f"{RECORDS}/w-acme")[0] == 200


def test_search_returns_only_rows_the_require_lets_through(box):
    _set_policy(box, ALLOW, REQUIRE)
    status, body = box.call("ann", "GET", "/api/search?q=shared")
    assert status == 200, body
    assert sorted(r["id"] for r in body["results"].get("widgets", [])) == ["w-acme"]
    status, body = box.call("zed", "GET", "/api/search?q=shared")
    assert status == 200 and body["results"].get("widgets", []) == []


def test_a_realtime_push_reaches_only_subscribers_the_require_lets_read_the_row(box):
    _set_policy(box, ALLOW, REQUIRE)
    subject = lambda user, account=None, roles=(): object_permissions.PermissionSubject(  # noqa: E731
        user_id=user, account_id=account, roles=roles)

    async def body():
        subscribers = {
            name: object_realtime.Subscriber(subject=sub, queue=asyncio.Queue(), collections={"widgets"})
            for name, sub in (("zed", subject("zed")), ("ann", subject("ann", "acme")),
                              ("root", subject("root", roles=("admin",))))}
        for subscriber in subscribers.values():
            object_server._realtime_hub.add(subscriber)
        try:
            object_server._realtime_publish("widgets", "w-none", "update", SEED[2])
            object_server._realtime_publish("widgets", "w-acme", "update", SEED[0])
            return {name: s.queue.qsize() for name, s in subscribers.items()}
        finally:
            for subscriber in subscribers.values():
                object_server._realtime_hub.remove(subscriber)

    assert asyncio.run(body()) == {"zed": 0, "ann": 1, "root": 2}


# --- writes ------------------------------------------------------------------------

def test_a_create_outside_the_fence_is_refused(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert box.call("zed", "POST", RECORDS, {"note": "n"})[0] == 403                       # no account at all
    assert box.call("ann", "POST", RECORDS, {"note": "n", "account_id": "globex"})[0] == 403
    assert box.call("ann", "POST", RECORDS, {"note": "n"})[0] == 403                       # left blank
    status, body = box.call("ann", "POST", RECORDS, {"note": "n", "account_id": "acme"})
    assert status == 201 and body["record"]["account_id"] == "acme"


def test_an_update_may_not_move_a_row_out_of_the_fence_nor_touch_one_outside_it(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert box.call("ann", "PUT", f"{RECORDS}/w-acme", {"account_id": "globex"})[0] == 403  # the new row fails
    assert box.call("ann", "PUT", f"{RECORDS}/w-acme", {"account_id": ""})[0] == 403        # blanked
    assert box.call("ann", "PUT", f"{RECORDS}/w-globex", {"account_id": "acme"})[0] in (403, 404)  # the stored row fails
    assert box.call("zed", "PUT", f"{RECORDS}/w-none", {"note": "mine"})[0] in (403, 404)
    assert box.call("ann", "PUT", f"{RECORDS}/w-acme", {"note": "changed"})[0] == 200
    stored = box.call("admin", "GET", f"{RECORDS}/w-globex")[1]["record"]
    assert stored["account_id"] == "globex", "nothing was written"


def test_a_delete_outside_the_fence_is_refused(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert box.call("zed", "DELETE", f"{RECORDS}/w-none")[0] in (403, 404)
    assert box.call("ann", "DELETE", f"{RECORDS}/w-globex")[0] in (403, 404)
    assert box.call("admin", "GET", f"{RECORDS}/w-none")[0] == 200
    assert box.call("ann", "DELETE", f"{RECORDS}/w-acme")[0] == 200


def test_the_admin_role_writes_across_the_fence(box):
    _set_policy(box, ALLOW, REQUIRE)
    assert box.call("root", "PUT", f"{RECORDS}/w-none", {"note": "fixed"})[0] == 200
    assert box.call("root", "POST", RECORDS, {"note": "n"})[0] == 201


# --- objects that read storage directly, and the helpers that sort rules -----------

def test_object_access_answers_as_the_record_api_does(box):
    _set_policy(box, ALLOW, REQUIRE)
    zed = object_access.Access({"user_id": "zed"}, base_dir=box.data_dir)
    ann = object_access.Access({"user_id": "ann", "account_id": "acme"}, base_dir=box.data_dir)
    assert zed.visible("widgets", SEED) == []
    assert [row["id"] for row in ann.visible("widgets", SEED)] == ["w-acme"]
    assert zed.readable("widgets", SEED[2]) is None
    assert zed.get("widgets", "w-none") is None
    assert not ann.can("update", "widgets", SEED[1])


def test_a_number_over_every_row_is_not_shown_to_someone_a_require_fences(box):
    """subject_reads_every_row (attention counts, exports): a broad allow is
    no longer proof of reading every row once a require applies to you."""
    policy = object_permissions.policy_from_dict({"rules": [ALLOW]})
    zed = object_permissions.PermissionSubject(user_id="zed")
    assert object_permissions.subject_reads_every_row(zed, "widgets", policy=policy)
    fenced = object_permissions.policy_from_dict({"rules": [ALLOW, REQUIRE]})
    assert not object_permissions.subject_reads_every_row(zed, "widgets", policy=fenced)
    root = object_permissions.PermissionSubject(user_id="root", roles=("admin",))
    assert object_permissions.subject_reads_every_row(root, "widgets", policy=fenced)
    clerks = object_permissions.policy_from_dict({"rules": [ALLOW, {**REQUIRE, "principal": "role:clerk"}]})
    assert object_permissions.subject_reads_every_row(zed, "widgets", policy=clerks), "not zed's fence"


def test_role_grants_and_denied_by_rule_keep_require_rules_beside_denies(box):
    """object_corrections asks two questions of a policy cut down to some of
    its rules. A require cut away there would stop applying."""
    policy = object_permissions.policy_from_dict({"rules": [
        {**ALLOW, "principal": "role:clerk"}, {**REQUIRE, "principal": "role:clerk"}]})

    class Caller:
        def __init__(self, subject):
            self.subject, self.policy, self.signed_in = subject, policy, True

    clerk = Caller(object_permissions.PermissionSubject(user_id="cy", account_id="acme", roles=("clerk",)))
    assert object_corrections.role_grants(clerk, "read", collection="widgets", record=SEED[0])
    assert not object_corrections.role_grants(clerk, "read", collection="widgets", record=SEED[1])
    assert object_corrections.denied_by_rule(clerk, "read", "widgets", SEED[1])
    assert not object_corrections.denied_by_rule(clerk, "read", "widgets", SEED[0])


def test_an_on_behalf_create_outside_the_fence_is_refused():
    on_behalf = {"effect": "allow", "principal": "role:clerk", "actions": ["create"], "collection": "widgets",
                 "on_behalf": True, "reason": "clerks enter rows for members"}
    policy = object_permissions.policy_from_dict({"rules": [on_behalf, {**REQUIRE, "principal": "role:clerk"}]})
    clerk = object_permissions.PermissionSubject(user_id="cy", account_id="acme", roles=("clerk",))
    inside = {"id": "x", "owner_id": "ann", "account_id": "acme"}
    outside = {"id": "y", "owner_id": "bob", "account_id": "globex"}
    assert object_permissions.check_create_on_behalf(clerk, policy=policy, collection="widgets", record=inside).allowed
    assert not object_permissions.check_create_on_behalf(clerk, policy=policy, collection="widgets",
                                                          record=outside).allowed
