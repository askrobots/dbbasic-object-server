"""A site route answers a non-owner what /objects/{id} answers them.

The owner rule (docs/http-api-contract.md "User objects"): a user object
`u_<id>_<name>` is read, run, changed and destroyed by user <id> and by the
operator, nobody else. /objects/{id} applied it before anything else; a
site route went straight to the permission gate. A simulated attacker
(user2) granted only a wide `registered` rule and create on `site_routes`
wrote a route `/rey-prices -> u_1_prices`, and GET /rey-prices returned
user1's data; POST ran user1's code with user2's body.

Now every path that runs an object by id applies the owner rule first, so a
non-owner gets the same 404 /objects/{id} gives them, and a `site_routes`
or `site_hosts` record cannot be written pointing at an object its writer
could not run through /objects/{id}.
"""

import asyncio
import json

import pytest

import object_permission_store
import object_records
import object_server


WIDE = {"effect": "allow", "principal": "registered",
        "actions": ["read", "execute", "create", "update", "delete"],
        "reason": "signed-in users can do everything"}
ROUTES_WRITABLE = {"effect": "allow", "principal": "registered",
                   "actions": ["create", "read", "update"], "collection": "site_routes"}
HOSTS_WRITABLE = {"effect": "allow", "principal": "registered",
                  "actions": ["create", "read", "update"], "collection": "site_hosts"}

USER_1 = {"X-DBBasic-User-Id": "1"}
USER_2 = {"X-DBBasic-User-Id": "2"}
USER_3 = {"X-DBBasic-User-Id": "3"}

SECRET = "made-up-secret-4471"


def call(method, path, headers=None, body=None):
    sent = {}
    raw = json.dumps(body).encode() if body is not None else b""

    async def run():
        hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        if body is not None:
            hdrs.append((b"content-type", b"application/json"))
        scope = {"type": "http", "method": method, "path": path, "query_string": b"",
                 "headers": hdrs}

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    return sent


@pytest.fixture
def box(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    (objects_dir / "users" / "1").mkdir(parents=True)
    (objects_dir / "tools").mkdir(parents=True)
    source = (
        "def GET(request):\n"
        f"    return {{'note': '{SECRET}'}}\n"
        "def POST(request):\n"
        f"    return {{'ran_with': request.get('item'), 'note': '{SECRET}'}}\n"
    )
    (objects_dir / "users" / "1" / "prices.py").write_text(source)
    (objects_dir / "tools" / "cli.py").write_text("def GET(request):\n    return {'tool': True}\n")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    monkeypatch.setenv("DBBASIC_USER_CODE_ISOLATION", "unsafe-dev")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [WIDE, ROUTES_WRITABLE, HOSTS_WRITABLE]},
        data_dir)
    return data_dir


def seed_route(data_dir, pattern, object_id):
    routes = data_dir / "collections" / "site_routes" / "records.tsv"
    routes.parent.mkdir(parents=True, exist_ok=True)
    if not routes.exists():
        routes.write_text("id\tpattern\tobject_id\n")
    with routes.open("a") as handle:
        handle.write(f"r{pattern.strip('/')}\t{pattern}\t{object_id}\n")


def not_found(response, object_id):
    assert response["status"] == 404, response
    assert json.loads(response["body"])["error"] == f"Object not found: {object_id}"
    assert SECRET.encode() not in response["body"]


@pytest.mark.parametrize("headers", [USER_2, USER_3])
def test_site_route_to_someone_elses_object_answers_what_objects_route_answers(box, headers):
    seed_route(box, "/rey-prices", "u_1_prices")

    routed = call("GET", "/rey-prices", headers)
    direct = call("GET", "/objects/u_1_prices", headers)

    not_found(direct, "u_1_prices")
    not_found(routed, "u_1_prices")


def test_site_route_post_does_not_run_someone_elses_code(box):
    seed_route(box, "/rey-prices", "u_1_prices")

    response = call("POST", "/rey-prices", USER_2, {"item": "sourdough"})

    not_found(response, "u_1_prices")
    assert b"sourdough" not in response["body"]


def test_site_route_still_runs_the_owners_own_object_for_the_owner(box):
    seed_route(box, "/my-prices", "u_1_prices")

    response = call("GET", "/my-prices", USER_1)

    assert response["status"] == 200, response
    assert SECRET.encode() in response["body"]


def test_site_route_to_a_system_object_is_unchanged(box):
    seed_route(box, "/tool", "tools_cli")

    assert call("GET", "/tool", USER_2)["status"] == 200


def test_site_host_home_object_naming_someone_elses_object_is_not_found(box):
    hosts = box / "collections" / "site_hosts" / "records.tsv"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("id\thost\tprefix\thome_object\nh1\tshop.example\tshop\tu_1_prices\n")

    response = call("GET", "/", {**USER_2, "Host": "shop.example"})

    not_found(response, "u_1_prices")


def test_site_host_prefix_naming_a_user_namespace_is_not_found(box):
    # convention_object_id("/prices", prefix="u_1") is u_1_prices.
    hosts = box / "collections" / "site_hosts" / "records.tsv"
    hosts.parent.mkdir(parents=True)
    hosts.write_text("id\thost\tprefix\nh1\tshop.example\tu_1\n")

    response = call("GET", "/prices", {**USER_2, "Host": "shop.example"})

    not_found(response, "u_1_prices")


# Writing the route. A route the writer could not run through /objects/{id}
# is refused, so nobody can publish a URL onto another user's object.

def routes_on_disk(data_dir):
    try:
        return object_records.read_collection_records("site_routes", base_dir=data_dir)
    except (LookupError, OSError, ValueError):
        return []


def test_creating_a_route_to_someone_elses_object_is_refused(box):
    response = call("POST", "/collections/site_routes/records", USER_2,
                    {"id": "rey-route-1", "pattern": "/rey-prices", "object_id": "u_1_prices"})

    assert response["status"] == 403, response
    payload = json.loads(response["body"])
    assert payload["code"] == "forbidden"
    assert payload["field"] == "object_id"
    assert routes_on_disk(box) == []


def test_creating_a_route_to_an_object_the_writer_may_not_run_is_refused(box):
    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [ROUTES_WRITABLE]}, box)

    response = call("POST", "/collections/site_routes/records", USER_2,
                    {"id": "r-tool", "pattern": "/tool", "object_id": "tools_cli"})

    assert response["status"] == 403, response
    assert routes_on_disk(box) == []


def test_owner_may_route_to_their_own_object(box):
    response = call("POST", "/collections/site_routes/records", USER_1,
                    {"id": "mine", "pattern": "/my-prices", "object_id": "u_1_prices"})

    assert response["status"] == 201, response


def test_route_to_a_system_object_the_writer_may_run_is_accepted(box):
    response = call("POST", "/collections/site_routes/records", USER_2,
                    {"id": "r-tool", "pattern": "/tool", "object_id": "tools_cli"})

    assert response["status"] == 201, response


def test_updating_a_route_onto_someone_elses_object_is_refused(box):
    created = call("POST", "/collections/site_routes/records", USER_2,
                   {"id": "r-tool", "pattern": "/tool", "object_id": "tools_cli"})
    assert created["status"] == 201, created

    response = call("PUT", "/collections/site_routes/records/r-tool", USER_2,
                    {"object_id": "u_1_prices"})

    assert response["status"] == 403, response
    assert [r["object_id"] for r in routes_on_disk(box)] == ["tools_cli"]


@pytest.mark.parametrize("field", ["home_object", "not_found_object"])
def test_site_host_naming_someone_elses_object_is_refused(box, field):
    response = call("POST", "/collections/site_hosts/records", USER_2,
                    {"id": "h1", "host": "shop.example", "prefix": "shop", field: "u_1_prices"})

    assert response["status"] == 403, response
    assert json.loads(response["body"])["field"] == field


def test_site_host_prefix_naming_someone_elses_namespace_is_refused(box):
    response = call("POST", "/collections/site_hosts/records", USER_2,
                    {"id": "h1", "host": "shop.example", "prefix": "u_1"})

    assert response["status"] == 403, response
    assert json.loads(response["body"])["field"] == "prefix"


# POST /permissions/check answers what the real call answers (snoop F3: it
# said "allowed: registered rule" where GET /objects/u_1_prices said 404).

ADMIN_TOKEN = "made-up-admin-token-for-the-check"


def check(subject, object_id, action="read"):
    response = call("POST", "/permissions/check",
                    {"Authorization": f"Token {ADMIN_TOKEN}"},
                    {"subject": subject, "action": action, "object_id": object_id})
    assert response["status"] == 200, response
    return json.loads(response["body"])["decision"]


@pytest.mark.parametrize("action", ["read", "execute"])
def test_permissions_check_answers_a_non_owner_the_real_404(box, monkeypatch, action):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)

    decision = check({"user_id": "2"}, "u_1_prices", action)
    real = call("GET", "/objects/u_1_prices", USER_2)

    assert decision["allowed"] is False
    assert decision["http_status"] == real["status"] == 404
    assert decision["reason"] == json.loads(real["body"])["error"]


def test_permissions_check_still_allows_the_owner_and_the_admin(box, monkeypatch):
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)

    assert check({"user_id": "1"}, "u_1_prices")["allowed"] is True
    assert check({"user_id": "9", "roles": ["admin"]}, "u_1_prices")["allowed"] is True
    assert check({"user_id": "2"}, "tools_cli")["allowed"] is True
