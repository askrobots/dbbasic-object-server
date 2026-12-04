"""A user object is in no system collection's permission scope.

An object is checked under the collection its name starts with, and a user
object `u_<id>_<name>` used to be checked under the collection `<name>`
starts with: `u_1_tools_cli` as a member of `tools`. A grant written for
the system collection then granted on a private object whose owner merely
picked that name. The owner rule on /objects/{id} hid this from other
users there; a site route pointing at the object did not.

Allow rules that name a collection no longer apply to a user object. Deny
rules are untouched: this change only ever refuses more.
"""

import asyncio
import json

import pytest

import object_permission_store
import object_permissions
import object_server


def policy(*rules, access_mode="role_based"):
    return object_permissions.policy_from_dict({"access_mode": access_mode, "rules": list(rules)})


def decide(subject, action, object_id, *rules, access_mode="role_based"):
    return object_server._object_permission_decision(
        subject, action, policy(*rules, access_mode=access_mode), object_id)


ANONYMOUS = object_permissions.PermissionSubject.anonymous()
OWNER = object_permissions.PermissionSubject(user_id="1")
OTHER = object_permissions.PermissionSubject(user_id="2", roles=("member",))

TOOLS_PUBLIC = {"effect": "allow", "principal": "public", "actions": ["execute", "read"],
                "collection": "tools"}
TOOLS_MEMBER = {"effect": "allow", "principal": "role:member", "actions": ["*"],
                "collection": "tools"}


@pytest.mark.parametrize("object_id", ["u_1_tools_cli", "u_1_tools", "u_1_deals"])
@pytest.mark.parametrize("action", ["read", "execute", "update", "delete", "source", "state",
                                    "logs", "files", "versions"])
def test_system_collection_grant_does_not_reach_a_user_object(object_id, action):
    rules = [
        TOOLS_PUBLIC,
        TOOLS_MEMBER,
        {**TOOLS_PUBLIC, "collection": "deals"},
        {**TOOLS_MEMBER, "collection": "deals"},
    ]

    assert not decide(ANONYMOUS, action, object_id, *rules).allowed
    assert not decide(OTHER, action, object_id, *rules).allowed


def test_system_collection_grant_still_covers_the_system_object():
    assert decide(ANONYMOUS, "execute", "tools_cli", TOOLS_PUBLIC).allowed
    assert decide(OTHER, "update", "tools_cli", TOOLS_MEMBER).allowed
    assert not decide(ANONYMOUS, "update", "tools_cli", TOOLS_PUBLIC).allowed


def test_owner_keeps_the_owner_fallback_on_their_object():
    decision = decide(OWNER, "execute", "u_1_tools_cli", TOOLS_PUBLIC)

    assert decision.allowed
    assert decision.reason == "object owner"


def test_rule_naming_the_user_object_still_shares_it():
    share = {"effect": "allow", "principal": "user:2", "actions": ["read"],
             "object_id": "u_1_tools_cli"}

    assert decide(OTHER, "read", "u_1_tools_cli", share).allowed
    assert not decide(OTHER, "update", "u_1_tools_cli", share).allowed


# A rule naming no collection and no object_id (a "wide" rule, like the old
# starter policy's `registered` read+execute) does not open a user object to
# anyone but its owner either (snoop F2): only a rule naming the object_id
# shares it. The owner keeps what they had.

WIDE = {"effect": "allow", "principal": "registered", "actions": ["*"],
        "reason": "signed-in users can do everything"}
WIDE_PUBLIC = {"effect": "allow", "principal": "public", "actions": ["read", "execute"]}


@pytest.mark.parametrize("mode", ["role_based", "public", "registered", "private"])
@pytest.mark.parametrize("action", ["read", "execute", "update", "delete", "source", "state"])
def test_wide_rule_does_not_reach_someone_elses_user_object(mode, action):
    assert not decide(OTHER, action, "u_1_x", WIDE, WIDE_PUBLIC, access_mode=mode).allowed
    assert not decide(ANONYMOUS, action, "u_1_x", WIDE, WIDE_PUBLIC, access_mode=mode).allowed


@pytest.mark.parametrize("mode", ["role_based", "public", "registered"])
def test_wide_rule_still_covers_system_objects_and_the_owner(mode):
    assert decide(OTHER, "execute", "tools_cli", WIDE, access_mode=mode).allowed
    assert decide(OWNER, "execute", "u_1_x", WIDE, access_mode=mode).allowed
    # The owner keeps a wide grant the fallback does not give (create).
    assert decide(OWNER, "create", "u_1_x", WIDE, access_mode=mode).allowed


def test_rule_naming_the_object_still_shares_it_beside_a_wide_rule():
    share = {"effect": "allow", "principal": "user:2", "actions": ["read"],
             "object_id": "u_1_x", "reason": "shared by owner"}

    assert decide(OTHER, "read", "u_1_x", WIDE, share).reason == "shared by owner"
    assert not decide(OTHER, "execute", "u_1_x", WIDE, share).allowed


def test_rule_naming_collection_and_user_object_does_not_grant():
    # Refused rather than guessed at: the collection half can no longer match.
    both = {"effect": "allow", "principal": "user:2", "actions": ["read"],
            "collection": "tools", "object_id": "u_1_tools_cli"}

    assert not decide(OTHER, "read", "u_1_tools_cli", both).allowed


def test_collection_deny_still_refuses_the_user_object():
    deny = {"effect": "deny", "principal": "registered", "actions": ["execute"],
            "collection": "tools"}
    opt_out = {"effect": "deny", "principal": "owner_fallback", "actions": ["delete"],
               "collection": "tools"}

    assert not decide(OWNER, "execute", "u_1_tools_cli", deny).allowed
    assert not decide(OWNER, "delete", "u_1_tools_cli", opt_out).allowed
    assert decide(OWNER, "read", "u_1_tools_cli", deny, opt_out).allowed


def call(path, headers=None):
    sent = {}

    async def run():
        scope = {
            "type": "http", "method": "GET", "path": path, "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    return sent


def test_site_route_to_a_user_object_is_not_opened_by_a_system_collection_rule(
        tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    (objects_dir / "users" / "1").mkdir(parents=True)
    (objects_dir / "tools").mkdir(parents=True)
    source = "def GET(request):\n    return {'ran': True}\n"
    (objects_dir / "users" / "1" / "tools_cli.py").write_text(source)
    (objects_dir / "tools" / "cli.py").write_text(source)
    routes = data_dir / "collections" / "site_routes" / "records.tsv"
    routes.parent.mkdir(parents=True)
    routes.write_text(
        "id\tpattern\tobject_id\n"
        "r1\t/private-tool\tu_1_tools_cli\n"
        "r2\t/public-tool\ttools_cli\n"
    )
    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [TOOLS_PUBLIC]}, data_dir)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")

    private = call("/private-tool")
    public = call("/public-tool")

    # The owner rule answers first now, as on /objects/{id}.
    assert private["status"] == 404
    assert json.loads(private["body"])["error"] == "Object not found: u_1_tools_cli"
    assert public["status"] == 200
    assert json.loads(public["body"])["ran"] is True


def test_collections_listing_groups_user_objects_under_their_owner(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    source = "def GET(request):\n    return {}\n"
    for relative in ("tools/export.py", "users/1/tools_cli.py", "users/1/deals.py"):
        path = objects_dir / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [TOOLS_PUBLIC]}, data_dir)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", "unit-test-only-admin-token")
    admin = {"authorization": "Token unit-test-only-admin-token"}

    for path in ("/admin/collections", "/collections"):
        sent = call(path, headers=admin)
        payload = json.loads(sent["body"])

        assert sent["status"] == 200
        by_name = {item["name"]: item for item in payload["collections"]}
        assert sorted(by_name) == ["deals", "tools"]
        assert payload["count"] == 2
        assert by_name["tools"]["object_count"] == 1
        assert by_name["tools"]["owners"] == ["system"]
        assert by_name["deals"]["object_count"] == 0
        assert by_name["deals"]["owners"] == []
        assert [group["owner"] for group in payload["user_objects"]] == ["1"]
        assert [item["object_id"] for item in payload["user_objects"][0]["objects"]] == [
            "u_1_deals", "u_1_tools_cli"]

    deals = json.loads(call("/admin/collections/deals", headers=admin)["body"])
    assert deals["collection"]["objects"] == []
    detail = json.loads(call("/admin/collections/tools", headers=admin)["body"])
    assert [item["object_id"] for item in detail["collection"]["objects"]] == ["tools_export"]
