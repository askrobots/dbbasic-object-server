"""The access mode alone never opens a user object to anyone but its owner.

`public`, `registered` and `subscription` allow read and execute without a
rule, on whatever object the gate is asked about. A user object
`u_<id>_<name>` is private to user <id> (docs/http-api-contract.md "User
objects"); /objects/{id} answers a non-owner 404 before the gate is asked,
but a site route pointing at the object asked the gate, and the mode said
yes: the object ran for an anonymous caller.

For a user object the mode now grants to the owner only. Everyone else
needs what they need in `role_based`: an admin role, or a rule naming the
`object_id`. Nothing refused before is allowed now.

Since then a site route also applies the owner rule before the gate
(tests/test_site_route_owner_rule.py), so over HTTP a non-owner gets the
404 /objects/{id} gives them whatever the policy says; the decisions below
are the gate's, which the operator and the owner still meet.
"""

import asyncio
import json

import pytest

import object_permission_store
import object_permissions
import object_server


def policy(*rules, access_mode):
    return object_permissions.policy_from_dict({"access_mode": access_mode, "rules": list(rules)})


def decide(subject, action, object_id, *rules, access_mode):
    return object_server._object_permission_decision(
        subject, action, policy(*rules, access_mode=access_mode), object_id)


ANONYMOUS = object_permissions.PermissionSubject.anonymous()
OWNER = object_permissions.PermissionSubject(user_id="1", subscriptions=("pro",))
OTHER = object_permissions.PermissionSubject(
    user_id="2", roles=("member",), subscriptions=("pro",))
ADMIN = object_permissions.PermissionSubject(user_id="3", roles=("admin",))

OPEN_MODES = ["public", "registered", "subscription"]
EVERY_MODE = OPEN_MODES + ["password", "role_based", "private"]
NOT_SHARED = "user object is not shared with this caller"


@pytest.mark.parametrize("mode", OPEN_MODES)
@pytest.mark.parametrize("action", ["read", "execute"])
def test_open_mode_does_not_grant_a_user_object_to_another_user(mode, action):
    decision = decide(OTHER, action, "u_1_x", access_mode=mode)

    assert not decision.allowed
    assert decision.reason == NOT_SHARED
    assert decision.http_status == 403


def test_public_mode_does_not_grant_a_user_object_to_an_anonymous_caller():
    decision = decide(ANONYMOUS, "execute", "u_1_x", access_mode="public")

    assert not decision.allowed
    assert decision.reason == NOT_SHARED


@pytest.mark.parametrize("mode,status", [("registered", 401), ("subscription", 402)])
def test_refusals_the_mode_already_gave_are_unchanged(mode, status):
    # An anonymous caller was refused by the mode itself; that answer stays.
    assert decide(ANONYMOUS, "execute", "u_1_x", access_mode=mode).http_status == status
    assert decide(OTHER, "update", "u_1_x", access_mode="public").reason == (
        "public access is read-only")


@pytest.mark.parametrize("mode", OPEN_MODES)
def test_open_mode_still_grants_system_objects(mode):
    assert decide(OTHER, "execute", "tools_cli", access_mode=mode).allowed
    assert decide(OTHER, "read", "x", access_mode=mode).allowed


def test_public_mode_still_grants_system_objects_to_anonymous():
    assert decide(ANONYMOUS, "execute", "tools_cli", access_mode="public").allowed


@pytest.mark.parametrize("mode", OPEN_MODES)
@pytest.mark.parametrize("action", ["read", "execute", "update", "delete"])
def test_owner_keeps_their_object_in_every_open_mode(mode, action):
    assert decide(OWNER, action, "u_1_x", access_mode=mode).allowed


@pytest.mark.parametrize("mode", EVERY_MODE)
def test_admin_role_is_still_decided_first(mode):
    decision = decide(ADMIN, "execute", "u_1_x", access_mode=mode)

    assert decision.allowed
    assert decision.reason == "admin role"


@pytest.mark.parametrize("mode", OPEN_MODES)
def test_rule_naming_the_object_still_shares_it(mode):
    share = {"effect": "allow", "principal": "user:2", "actions": ["read"],
             "object_id": "u_1_x", "reason": "shared by owner"}

    decision = decide(OTHER, "read", "u_1_x", share, access_mode=mode)

    assert decision.allowed
    assert decision.reason == "shared by owner"
    assert not decide(OTHER, "execute", "u_1_x", share, access_mode=mode).allowed
    assert not decide(OTHER, "read", "u_1_y", share, access_mode=mode).allowed


def test_public_rule_naming_the_object_shares_it_with_anonymous():
    share = {"effect": "allow", "principal": "public", "actions": ["execute"],
             "object_id": "u_1_x"}

    assert decide(ANONYMOUS, "execute", "u_1_x", share, access_mode="public").allowed
    assert decide(ANONYMOUS, "execute", "u_1_x", share, access_mode="role_based").allowed


@pytest.mark.parametrize("mode", OPEN_MODES)
def test_deny_rules_still_refuse_first(mode):
    deny = {"effect": "deny", "principal": "registered", "actions": ["execute"],
            "object_id": "u_1_x", "reason": "switched off"}
    share = {"effect": "allow", "principal": "user:2", "actions": ["execute"],
             "object_id": "u_1_x"}

    assert decide(OTHER, "execute", "u_1_x", deny, share, access_mode=mode).reason == (
        "switched off")
    assert decide(OWNER, "execute", "u_1_x", deny, access_mode=mode).reason == "switched off"


@pytest.mark.parametrize("mode", EVERY_MODE)
@pytest.mark.parametrize("subject", [ANONYMOUS, OTHER, OWNER, ADMIN])
@pytest.mark.parametrize("action", ["read", "execute", "update", "delete", "source", "share"])
@pytest.mark.parametrize("object_id", ["u_1_x", "u_1_tools_cli", "tools_cli"])
def test_nothing_refused_by_the_policy_engine_is_allowed_now(mode, subject, action, object_id):
    rules = [
        {"effect": "allow", "principal": "user:2", "actions": ["read"], "object_id": "u_1_x"},
        {"effect": "allow", "principal": "role:member", "actions": ["execute"]},
    ]
    active = policy(*rules, access_mode=mode)

    before = object_permissions.check_permission(
        subject, action, policy=active,
        collection=object_server._object_collection(object_id), object_id=object_id)
    after = object_server._object_permission_decision(subject, action, active, object_id)

    assert before.allowed or not after.allowed
    if object_permissions.parse_user_object_id(object_id) is None:
        assert after == before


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


@pytest.fixture
def site(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    (objects_dir / "users" / "1").mkdir(parents=True)
    (objects_dir / "tools").mkdir(parents=True)
    source = "def GET(request):\n    return {'ran': True}\n"
    (objects_dir / "users" / "1" / "x.py").write_text(source)
    (objects_dir / "tools" / "cli.py").write_text(source)
    routes = data_dir / "collections" / "site_routes" / "records.tsv"
    routes.parent.mkdir(parents=True)
    routes.write_text(
        "id\tpattern\tobject_id\n"
        "r1\t/private-tool\tu_1_x\n"
        "r2\t/public-tool\ttools_cli\n"
    )
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")

    def set_policy(access_mode, *rules):
        object_permission_store.replace_policy(
            {"access_mode": access_mode, "rules": list(rules)}, data_dir)

    return set_policy


USER_2 = {"X-DBBasic-User-Id": "2"}


NOT_FOUND = "Object not found: u_1_x"


def test_public_mode_site_route_to_a_user_object_refuses_an_anonymous_caller(site):
    site("public")

    private = call("/private-tool")
    public = call("/public-tool")

    assert private["status"] == 404
    assert json.loads(private["body"])["error"] == NOT_FOUND
    assert b"ran" not in private["body"]
    assert public["status"] == 200
    assert json.loads(public["body"])["ran"] is True


def test_registered_mode_site_route_to_a_user_object_refuses_another_user(site):
    site("registered")

    private = call("/private-tool", USER_2)
    public = call("/public-tool", USER_2)

    assert private["status"] == 404
    assert json.loads(private["body"])["error"] == NOT_FOUND
    assert public["status"] == 200
    assert call("/private-tool")["status"] == 404


@pytest.mark.parametrize("mode", ["public", "registered"])
def test_site_route_to_a_user_object_is_not_refused_to_its_owner_by_the_gate(site, mode):
    site(mode)

    owner = call("/private-tool", {"X-DBBasic-User-Id": "1"})

    assert json.loads(owner["body"]).get("error") != NOT_SHARED
    assert owner["status"] not in (401, 404)


@pytest.mark.parametrize("mode", ["public", "registered"])
def test_site_route_to_a_user_object_answers_a_shared_user_what_objects_route_does(site, mode):
    # A rule naming the object passes the gate (test_rule_naming_the_object_
    # still_shares_it), but /objects/{id} answers a non-owner 404 before the
    # gate is asked, and a site route now answers exactly the same.
    site(mode, {"effect": "allow", "principal": "user:2", "actions": ["execute", "read"],
                "object_id": "u_1_x"})

    for headers in (USER_2, {"X-DBBasic-User-Id": "5"}):
        routed = call("/private-tool", headers)
        direct = call("/objects/u_1_x", headers)
        assert routed["status"] == direct["status"] == 404
        assert json.loads(routed["body"])["error"] == NOT_FOUND


@pytest.mark.parametrize("mode", ["public", "registered", "role_based"])
def test_objects_route_answers_a_non_owner_the_same_404_in_every_mode(site, mode):
    site(mode)

    for headers in (None, USER_2):
        direct = call("/objects/u_1_x", headers)
        assert direct["status"] == 404
        assert json.loads(direct["body"])["error"] == "Object not found: u_1_x"


@pytest.mark.parametrize("mode", ["public", "registered", "role_based"])
def test_objects_listing_never_shows_another_users_object(site, mode):
    site(mode)

    for headers in (None, USER_2):
        listing = call("/objects", headers)
        assert b"u_1_x" not in listing.get("body", b"")


# POST /permissions/check previews a decision. For an object it must be the
# answer the real call gives: the owner rule's 404 for someone else's user
# object, otherwise the decision the route gate makes (both call
# _object_permission_decision).

ADMIN_TOKEN = "test-admin-token-for-the-check-route"
SHARE_WITH_2 = {"effect": "allow", "principal": "user:2", "actions": ["execute", "read"],
                "object_id": "u_1_x"}
MEMBERS_RUN_TOOLS = {"effect": "allow", "principal": "registered", "actions": ["execute"],
                     "collection": "tools"}


def check(payload):
    sent = {}

    async def run():
        scope = {
            "type": "http", "method": "POST", "path": "/permissions/check", "query_string": b"",
            "headers": [(b"authorization", f"Token {ADMIN_TOKEN}".encode()),
                        (b"content-type", b"application/json")],
        }
        body = json.dumps(payload).encode()

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    assert sent["status"] == 200, sent
    return json.loads(sent["body"])["decision"]


def path_object(path):
    return {"/private-tool": "u_1_x", "/public-tool": "tools_cli"}[path]


def gate(path, user_id, monkeypatch):
    """What the route gate decided for a GET on a site route: the decision
    it handed to the audit log, so an allowed request is seen as allowed
    whatever the object does afterwards."""
    seen = []
    real = object_server._object_permission_decision

    def spy(*args, **kwargs):
        decision = real(*args, **kwargs)
        seen.append(decision)
        return decision

    monkeypatch.setattr(object_server, "_object_permission_decision", spy)
    response = call(path, {"X-DBBasic-User-Id": user_id} if user_id else None)
    monkeypatch.setattr(object_server, "_object_permission_decision", real)
    if not seen:
        # The owner rule answered before the gate was asked.
        assert response["status"] == 404, response
        decision = object_server._foreign_user_object_decision(path_object(path))
        assert json.loads(response["body"])["error"] == decision.reason
        return object_permissions.decision_to_dict(decision), response
    assert len(seen) == 1, seen
    if not seen[0].allowed:
        assert response["status"] == seen[0].http_status
        assert json.loads(response["body"])["error"] == seen[0].reason
    return object_permissions.decision_to_dict(seen[0]), response


@pytest.mark.parametrize("mode", ["public", "registered", "role_based"])
@pytest.mark.parametrize("user_id", [None, "1", "2", "5"])
@pytest.mark.parametrize("path,object_id", [("/private-tool", "u_1_x"),
                                            ("/public-tool", "tools_cli")])
@pytest.mark.parametrize("rules", [(), (SHARE_WITH_2,), (MEMBERS_RUN_TOOLS,)],
                         ids=["no-rules", "shared-with-2", "tools-rule"])
def test_permissions_check_answers_what_the_gate_answers_for_an_object(
        site, monkeypatch, mode, user_id, path, object_id, rules):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    site(mode, *rules)
    subject = {"user_id": user_id} if user_id else None

    gate_decision, response = gate(path, user_id, monkeypatch)
    stored = check({"subject": subject, "action": "execute", "object_id": object_id})
    inline = check({"subject": subject, "action": "execute", "object_id": object_id,
                    "policy": {"access_mode": mode, "rules": list(rules)}})

    assert stored == gate_decision
    assert inline == gate_decision
    if object_id == "tools_cli":
        assert (response["status"] == 200) == gate_decision["allowed"]


@pytest.mark.parametrize("mode", ["public", "registered"])
def test_permissions_check_no_longer_says_allowed_for_someone_elses_user_object(
        site, monkeypatch, mode):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    site(mode)

    decision = check({"subject": {"user_id": "2"}, "action": "execute", "object_id": "u_1_x"})

    assert decision["allowed"] is False
    assert decision["reason"] == NOT_FOUND
    assert decision["http_status"] == 404


def test_permissions_check_reads_the_collection_out_of_the_object_id(site, monkeypatch):
    # The gate never takes a collection from the caller; neither does the
    # preview. Naming `tools` beside a user object does not put it in tools.
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    site("role_based", MEMBERS_RUN_TOOLS)

    user_object = check({"subject": {"user_id": "2"}, "action": "execute",
                         "object_id": "u_1_x", "collection": "tools"})
    misfiled = check({"subject": {"user_id": "2"}, "action": "execute",
                      "object_id": "site_home", "collection": "tools"})
    system_object = check({"subject": {"user_id": "2"}, "action": "execute",
                           "object_id": "tools_cli"})

    assert user_object["allowed"] is False
    assert misfiled["allowed"] is False
    assert system_object["allowed"] is True


def test_permissions_check_for_a_collection_is_unchanged(site, monkeypatch):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    site("role_based", MEMBERS_RUN_TOOLS)
    active = object_permissions.policy_from_dict(
        {"access_mode": "role_based", "rules": [MEMBERS_RUN_TOOLS]})

    for subject, payload in ((OTHER, {"user_id": "2", "roles": ["member"],
                                      "subscriptions": ["pro"]}), (ANONYMOUS, None)):
        expected = object_permissions.decision_to_dict(object_permissions.check_permission(
            subject, "execute", policy=active, collection="tools"))
        assert check({"subject": payload, "action": "execute", "collection": "tools"}) == expected


def test_permissions_check_honours_now_for_an_object(site, monkeypatch):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    site("role_based", {**MEMBERS_RUN_TOOLS, "expires_at": "2030-01-01T00:00:00Z"})
    ask = {"subject": {"user_id": "2"}, "action": "execute", "object_id": "tools_cli"}

    assert check({**ask, "now": "2029-12-31T00:00:00Z"})["allowed"] is True
    assert check({**ask, "now": "2030-01-02T00:00:00Z"})["allowed"] is False
