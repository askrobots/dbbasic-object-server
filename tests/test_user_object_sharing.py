"""An owner shares a user object with named users; nobody else gets in.

docs/user-object-sharing.md. Until this, a user object `u_<id>_<name>` was
reachable by its owner and the operator only: a simulated dog groomer built
an appointment book and could not let her employee see the list without the
phone numbers, and the documented "sharing is just a rule" reached no route.

The claims here are the ones that would hurt if they broke:

- a share opens the object to the user it names, for the methods it names,
  and to nobody and nothing else;
- everybody else still gets byte-for-byte the answer a missing object gets
  (no existence oracle), on every route;
- only the owner and the operator write a share -- not a grantee, not
  another user, not a policy rule however wide;
- a share grants the object's own answers, never its source, state, logs or
  files, so what the owner's code hides stays hidden;
- POST /permissions/check says what the real call does.
"""

import asyncio
import inspect
import json
import re
from urllib.parse import urlsplit

import pytest

import object_permission_store
import object_records
import object_server
import object_user_shares


WIDE = {"effect": "allow", "principal": "registered",
        "actions": ["read", "execute", "create", "update", "delete", "share", "source", "state"],
        "reason": "signed-in users can do everything"}
ROUTES_WRITABLE = {"effect": "allow", "principal": "registered",
                   "actions": ["create", "read", "update"], "collection": "site_routes"}

USER_1 = {"X-DBBasic-User-Id": "1"}
USER_2 = {"X-DBBasic-User-Id": "2"}
USER_3 = {"X-DBBasic-User-Id": "3"}
ANONYMOUS = {}
ADMIN_TOKEN = "made-up-admin-token-for-sharing"
ADMIN = {"Authorization": f"Token {ADMIN_TOKEN}"}

PHONE = "555-0101-made-up"
SHARES = "/objects/u_1_book?shares=true"

# The documented pattern: the object reads `_identity` and decides what each
# caller gets. The owner sees phone numbers; anyone else it is shared with
# does not.
BOOK_SOURCE = f'''
OWNER = "1"
ROWS = [{{"dog": "Biscuit", "time": "10:00", "phone": "{PHONE}"}}]

def GET(request):
    me = request["_identity"]["user_id"]
    if me == OWNER:
        return {{"appointments": ROWS, "viewer": me}}
    return {{"appointments": [{{"dog": r["dog"], "time": r["time"]}} for r in ROWS], "viewer": me}}

def POST(request):
    return {{"posted_by": request["_identity"]["user_id"], "dog": request.get("dog")}}

def PUT(request):
    return {{"put_by": request["_identity"]["user_id"]}}

def DELETE(request):
    return {{"deleted_by": request["_identity"]["user_id"]}}
'''


def call(method, target, headers=None, body=None):
    sent = {}
    raw = json.dumps(body).encode() if body is not None else b""
    parts = urlsplit(target)

    async def run():
        hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        if body is not None:
            hdrs.append((b"content-type", b"application/json"))
        scope = {"type": "http", "method": method, "path": parts.path,
                 "query_string": parts.query.encode(), "headers": hdrs}

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                sent["status"] = message["status"]
                sent["headers"] = [(k.decode().lower(), v.decode())
                                   for k, v in message.get("headers", [])]
            elif message["type"] == "http.response.body":
                sent["body"] = sent.get("body", b"") + message.get("body", b"")

        await object_server.app(scope, receive, send)

    asyncio.run(run())
    try:
        sent["json"] = json.loads(sent["body"]) if sent.get("body") else None
    except ValueError:
        sent["json"] = None
    return sent


def same_answer(response):
    """An answer with the one field that differs per request removed."""
    payload = dict(response["json"])
    payload.pop("correlation_id", None)
    return response["status"], payload


def assert_stranger_404(response, object_id="u_1_book"):
    """Exactly what a missing object answers, with the id swapped in."""
    assert response["status"] == 404, response
    payload = dict(response["json"])
    payload.pop("correlation_id", None)
    assert payload == {"status": "error", "error": f"Object not found: {object_id}"}, payload
    assert PHONE.encode() not in response["body"]


def make_box(tmp_path, monkeypatch, enforce):
    objects_dir = tmp_path / "objects"
    data_dir = tmp_path / "data"
    (objects_dir / "users" / "1").mkdir(parents=True)
    (objects_dir / "users" / "3").mkdir(parents=True)
    (objects_dir / "users" / "1" / "book.py").write_text(BOOK_SOURCE)
    (objects_dir / "users" / "3" / "other.py").write_text("def GET(request):\n    return {'three': 1}\n")
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
    monkeypatch.setenv("DBBASIC_USER_CODE_ISOLATION", "unsafe-dev")
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv(object_server.USER_OBJECT_SHARING_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    if enforce:
        # The widest policy an operator could write: it must open nothing.
        monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
        object_permission_store.replace_policy(
            {"access_mode": "role_based", "rules": [WIDE, ROUTES_WRITABLE]}, data_dir)
    return data_dir


@pytest.fixture(params=["enforced", "unenforced"])
def box(request, tmp_path, monkeypatch):
    """The owner rule and its one exception hold with the permission gate on
    and with it off: neither is the policy's to give."""
    return make_box(tmp_path, monkeypatch, request.param == "enforced")


@pytest.fixture
def enforced(tmp_path, monkeypatch):
    return make_box(tmp_path, monkeypatch, True)


def share(user_id=2, methods=None, headers=USER_1, target=SHARES):
    body = {"user_id": user_id}
    if methods is not None:
        body["methods"] = methods
    return call("PUT", target, headers, body)


# Nothing opens by default.

@pytest.mark.parametrize("headers", [USER_2, USER_3, ANONYMOUS])
def test_an_unshared_object_answers_everyone_else_what_a_missing_one_does(box, headers):
    real = call("GET", "/objects/u_1_book", headers)
    missing = call("GET", "/objects/u_1_nothing_here", headers)

    assert_stranger_404(real)
    assert_stranger_404(missing, "u_1_nothing_here")


def test_with_sharing_switched_off_a_stored_share_opens_nothing(box, monkeypatch):
    assert share()["status"] == 200
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200

    monkeypatch.delenv(object_server.USER_OBJECT_SHARING_ENV)

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    listing = call("GET", "/objects", USER_2)
    assert b"u_1_book" not in listing["body"]


def test_with_sharing_switched_off_the_owner_still_reads_and_revokes_and_nothing_else(
        box, monkeypatch):
    """Shares are kept while the switch is off and work again when it comes
    back on, so an owner must be able to see and clear them meanwhile.
    Granting is not possible, and a PUT's `shares` key goes to the object
    as it did before sharing existed."""
    (box.parent / "objects" / "users" / "1" / "q.py").write_text(
        "def PUT(request):\n    return {'put': request.get('user_id'), 'got': request.get('shares')}\n")
    assert share()["status"] == 200
    assert share(target="/objects/u_1_q?shares=true")["status"] == 200
    monkeypatch.delenv(object_server.USER_OBJECT_SHARING_ENV)

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert_stranger_404(call("GET", SHARES, USER_2))
    assert_stranger_404(call("DELETE", SHARES + "&user_id=2", USER_3))
    listed = call("GET", SHARES, USER_1)
    assert listed["status"] == 200 and listed["json"]["sharing_enabled"] is False
    assert [s["user_id"] for s in listed["json"]["shares"]] == ["2"]

    put = call("PUT", "/objects/u_1_q?shares=true", USER_1, {"user_id": 3})
    assert put["json"] == {"put": 3, "got": None}  # the object ran; its body is the JSON sent
    assert [s["user_id"] for s in object_user_shares.list_shares("u_1_q", base_dir=box)] == ["2"]

    revoked = call("DELETE", SHARES + "&user_id=2", USER_1)
    assert revoked["status"] == 200 and revoked["json"]["revoked"] is True
    assert call("DELETE", "/objects/u_1_q?shares=true&user_id=2", ADMIN)["json"]["revoked"] is True
    monkeypatch.setenv(object_server.USER_OBJECT_SHARING_ENV, "true")
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert_stranger_404(call("PUT", "/objects/u_1_q", USER_2, {}), "u_1_q")


@pytest.mark.parametrize("switch", ["on", "off"])
def test_a_system_object_keeps_its_own_shares_query_key(box, monkeypatch, switch):
    """`shares` belongs to the share list only on a user object. A system
    object that reads a `shares` parameter runs as it always did, for
    every caller its rules admit, whichever way the switch is set."""
    if switch == "off":
        monkeypatch.delenv(object_server.USER_OBJECT_SHARING_ENV)
    (box.parent / "objects" / "tools").mkdir()
    (box.parent / "objects" / "tools" / "cli.py").write_text(
        "def GET(request):\n    return {'got': request.get('shares')}\n")

    for headers in (USER_1, USER_3, ADMIN):
        with_flag = call("GET", "/objects/tools_cli?shares=true", headers)
        control = call("GET", "/objects/tools_cli?shares=1", headers)
        assert with_flag["status"] == control["status"] == 200, (headers, with_flag)
        assert with_flag["json"] == {"got": "true"}
    assert call("PUT", "/objects/tools_cli?shares=true", ADMIN, {"user_id": 2})["status"] != 200 \
        or not (box / object_user_shares.SHARES_DIR).exists()
    assert not (box / object_user_shares.SHARES_DIR).exists()


# What a share opens, and the field-hiding pattern.

def test_the_grantee_gets_the_objects_answer_and_the_object_hides_what_it_chooses(box):
    granted = share()
    assert granted["status"] == 200, granted
    assert granted["json"]["share"]["methods"] == ["GET"]
    assert granted["json"]["share"]["granted_by"] == "1"

    employee = call("GET", "/objects/u_1_book", USER_2)
    owner = call("GET", "/objects/u_1_book", USER_1)

    assert employee["status"] == 200, employee
    assert employee["json"] == {"appointments": [{"dog": "Biscuit", "time": "10:00"}], "viewer": "2"}
    assert PHONE.encode() not in employee["body"]
    assert PHONE.encode() in owner["body"]


@pytest.mark.parametrize("headers", [USER_3, ANONYMOUS])
def test_a_share_with_one_user_opens_nothing_to_anyone_else(box, headers):
    assert share()["status"] == 200

    assert_stranger_404(call("GET", "/objects/u_1_book", headers))
    assert_stranger_404(call("POST", "/objects/u_1_book", headers, {"dog": "Rex"}))


def test_a_share_is_for_get_only_unless_the_owner_names_more(box):
    assert share()["status"] == 200

    for method in ("POST", "PUT", "DELETE"):
        assert_stranger_404(call(method, "/objects/u_1_book", USER_2, {"dog": "Rex"}))


def test_a_share_naming_post_lets_the_grantee_post_and_nothing_further(box):
    assert share(methods=["get", "POST"])["status"] == 200

    posted = call("POST", "/objects/u_1_book", USER_2, {"dog": "Rex"})

    assert posted["status"] == 200, posted
    assert posted["json"] == {"posted_by": "2", "dog": "Rex"}
    assert_stranger_404(call("PUT", "/objects/u_1_book", USER_2, {"x": 1}))
    assert_stranger_404(call("DELETE", "/objects/u_1_book", USER_2))


def test_a_share_naming_every_method_runs_each_of_the_objects_methods(box):
    assert share(methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200

    assert call("PUT", "/objects/u_1_book", USER_2, {"x": 1})["json"] == {"put_by": "2"}
    assert call("DELETE", "/objects/u_1_book", USER_2)["json"] == {"deleted_by": "2"}


GRANTEE_NEVER = [
    ("GET", "/objects/u_1_book?state=true", None),
    ("GET", "/objects/u_1_book?source=true", None),
    ("GET", "/objects/u_1_book?logs=true", None),
    ("GET", "/objects/u_1_book?versions=true", None),
    ("GET", "/objects/u_1_book?version=1", None),
    ("GET", "/objects/u_1_book?files=true", None),
    ("GET", "/objects/u_1_book?file=notes.txt", None),
    ("GET", "/objects/u_1_book?metadata=true", None),
    ("GET", "/objects/u_1_book?schedules=true", None),
    ("GET", "/objects/u_1_book?changes=true", None),
    ("GET", "/objects/u_1_book?source_changes=true", None),
    ("GET", SHARES, None),
    ("PUT", "/objects/u_1_book?source=true", {"code": "def GET(request):\n    return {'pwned': 1}\n"}),
    ("DELETE", "/objects/u_1_book?destroy=true", None),
    ("POST", "/objects/u_1_book", {"action": "rollback", "version_id": 1}),
]


@pytest.mark.parametrize("method,target,body", GRANTEE_NEVER)
def test_a_grantee_with_every_method_still_gets_nothing_but_the_objects_answers(
        box, monkeypatch, method, target, body):
    monkeypatch.setenv("DBBASIC_ENABLE_USER_SOURCE_WRITES", "true")
    assert share(methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200

    assert_stranger_404(call(method, target, USER_2, body))
    assert BOOK_SOURCE in (box.parent / "objects" / "users" / "1" / "book.py").read_text()


def test_every_flag_and_action_the_object_routes_recognise_is_closed_to_a_grantee():
    """A flag added to the /objects/{id} router or to any of its handlers
    (a new ?thing=true view, a new POST action the server takes for itself)
    and not to the one list a share refuses would hand it to every grantee.
    This reads their source and fails until the new name is listed."""
    app_source = inspect.getsource(object_server._handle_http)
    start = app_source.index('if path.startswith(f"{http_api_contract.OBJECTS_PATH}/"):')
    router = app_source[start:app_source.index("_handle_site_route(", start)]
    sources = [router] + [
        inspect.getsource(getattr(object_server, name))
        for name in object_server._OBJECT_ROUTE_HANDLERS
    ]
    text = "\n".join(sources)
    true_flags = set(re.findall(r'query\.get\("(\w+)"\) == "true"', text))
    presence = set(re.findall(r'"(\w+)" in query', text))
    actions = set(re.findall(r'payload\.get\("action"\) == "(\w+)"', text))

    assert {"source", "destroy", "shares", "state"} <= true_flags, "the guard no longer reads the routes"
    assert actions == {"rollback"}, "the guard no longer reads _handle_object_post"
    assert true_flags <= object_server._OBJECT_OWNER_ONLY_TRUE_FLAGS
    assert presence <= object_server._OBJECT_OWNER_ONLY_PRESENCE_KEYS
    assert actions <= object_server._OBJECT_OWNER_ONLY_POST_ACTIONS
    assert object_server.SENSITIVE_GET_FLAGS <= object_server._OBJECT_OWNER_ONLY_TRUE_FLAGS


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE"])
def test_an_owner_only_flag_is_refused_to_a_grantee_on_every_method(box, method):
    assert share(methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200

    for flag in sorted(object_server._OBJECT_OWNER_ONLY_TRUE_FLAGS):
        assert_stranger_404(call(method, f"/objects/u_1_book?{flag}=true", USER_2))
    for key in sorted(object_server._OBJECT_OWNER_ONLY_PRESENCE_KEYS):
        assert_stranger_404(call(method, f"/objects/u_1_book?{key}=1", USER_2))


# Who may share.

def test_a_grantee_cannot_pass_the_share_on_or_change_it(box):
    assert share(methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200
    before = object_user_shares.list_shares("u_1_book", base_dir=box)

    assert_stranger_404(share(user_id=3, headers=USER_2))
    assert_stranger_404(share(user_id=2, methods=["GET", "POST"], headers=USER_2))
    assert_stranger_404(call("DELETE", SHARES + "&user_id=2", USER_2))

    assert object_user_shares.list_shares("u_1_book", base_dir=box) == before
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_3))


@pytest.mark.parametrize("headers", [USER_2, USER_3, ANONYMOUS])
def test_nobody_but_the_owner_and_the_operator_writes_a_share(box, headers):
    response = share(user_id=2, headers=headers)

    assert_stranger_404(response)
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []


def test_an_owner_cannot_share_somebody_elses_object(box):
    response = share(user_id=2, headers=USER_1, target="/objects/u_3_other?shares=true")

    assert_stranger_404(response, "u_3_other")
    assert object_user_shares.list_shares("u_3_other", base_dir=box) == []
    assert_stranger_404(call("GET", "/objects/u_3_other", USER_2), "u_3_other")


def test_an_object_that_does_not_exist_is_not_shared_ahead_of_time(box):
    response = share(target="/objects/u_1_later?shares=true")

    assert response["status"] == 404, response
    assert object_user_shares.list_shares("u_1_later", base_dir=box) == []


def test_the_operator_may_share_and_revoke_for_the_owner(box):
    granted = share(headers=ADMIN)

    assert granted["status"] == 200, granted
    assert granted["json"]["share"]["granted_by"] == "operator"
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200
    assert call("DELETE", SHARES + "&user_id=2", ADMIN)["json"]["revoked"] is True
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))


@pytest.mark.parametrize("who", [
    "registered", "public", "role:staff", "account:acme", "*", "", None, 0, -2, True,
    "2 or 3", [2, 3], 1,  # 1 is the owner
])
def test_a_share_names_one_other_user_id_and_nothing_wider(box, who):
    response = share(user_id=who)

    assert response["status"] == 400, response
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))


@pytest.mark.parametrize("methods", [[], ["PATCH"], "GET", ["GET", "source"], [1]])
def test_a_share_names_only_the_objects_own_methods(box, methods):
    response = share(methods=methods)

    assert response["status"] == 400, response
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []


def test_a_share_to_a_user_id_nobody_holds_is_kept_and_opens_nothing(box):
    """The id is not looked up: the box may have no user list (identity
    sources), and refusing unknown ids would tell any signed-in user which
    ids exist. So the answer is the same as for a real user."""
    ghost = share(user_id=987654)
    real = share(user_id=2)

    assert ghost["status"] == real["status"] == 200
    assert set(ghost["json"]["share"]) == set(real["json"]["share"])
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_3))
    assert_stranger_404(call("GET", "/objects/u_1_book", ANONYMOUS))


def test_an_object_is_shared_with_at_most_fifty_users(box, monkeypatch):
    monkeypatch.setattr(object_user_shares, "MAX_GRANTEES_PER_OBJECT", 2)
    assert share(user_id=2)["status"] == 200
    assert share(user_id=3)["status"] == 200

    refused = share(user_id=4)

    assert refused["status"] == 403, refused
    assert refused["json"]["limit"] == "user_object_share_grantees"
    assert share(user_id=3, methods=["GET", "POST"])["status"] == 200  # a change, not a new grantee
    assert_stranger_404(call("GET", "/objects/u_1_book", {"X-DBBasic-User-Id": "4"}))


# Revoking, and the trail.

def test_a_revoked_share_is_the_strangers_404_again_at_once(box):
    assert share(methods=["GET", "POST"])["status"] == 200
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200

    revoked = call("DELETE", SHARES, USER_1, {"user_id": 2})

    assert revoked["status"] == 200 and revoked["json"]["revoked"] is True
    assert revoked["json"]["shares"] == []
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert_stranger_404(call("POST", "/objects/u_1_book", USER_2, {"dog": "Rex"}))
    again = call("DELETE", SHARES, USER_1, {"user_id": 2})
    assert again["status"] == 200 and again["json"]["revoked"] is False


def test_narrowing_a_share_takes_the_dropped_methods_away(box):
    assert share(methods=["GET", "POST"])["status"] == 200
    assert share(methods=["GET"])["status"] == 200

    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200
    assert_stranger_404(call("POST", "/objects/u_1_book", USER_2, {"dog": "Rex"}))


def test_the_owner_reads_who_has_the_object_and_who_changed_that(box):
    share(user_id=2)
    share(user_id=3, methods=["GET", "POST"], headers=ADMIN)
    call("DELETE", SHARES + "&user_id=2", USER_1)

    listed = call("GET", SHARES, USER_1)

    assert listed["status"] == 200, listed
    assert [(s["user_id"], s["methods"], s["granted_by"]) for s in listed["json"]["shares"]] == [
        ("3", ["GET", "POST"], "operator")]
    assert [(h["event"], h["user_id"], h["actor"]) for h in listed["json"]["history"]] == [
        ("revoke", "2", "1"), ("grant", "3", "operator"), ("grant", "2", "1")]
    assert all(h["owner_user_id"] == "1" and h["object_id"] == "u_1_book"
               for h in listed["json"]["history"])


def test_destroying_an_object_drops_its_shares_so_a_new_one_is_not_born_shared(box, monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_USER_SOURCE_WRITES", "true")
    assert share()["status"] == 200

    destroyed = call("DELETE", "/objects/u_1_book?destroy=true", USER_1)
    assert destroyed["status"] == 200, destroyed
    created = call("POST", "/objects", USER_1,
                   {"name": "book", "code": "def GET(request):\n    return {'new': 'private'}\n"})
    assert created["status"] == 201, created

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []
    assert object_user_shares.history("u_1_book", base_dir=box)[0]["event"] == "object_destroyed"


# The same decision on every route.

def seed_route(data_dir, pattern, object_id):
    routes = data_dir / "collections" / "site_routes" / "records.tsv"
    routes.parent.mkdir(parents=True, exist_ok=True)
    if not routes.exists():
        routes.write_text("id\tpattern\tobject_id\n")
    with routes.open("a") as handle:
        handle.write(f"r{pattern.strip('/')}\t{pattern}\t{object_id}\n")


def test_the_owners_site_route_answers_each_caller_what_the_object_route_does(box):
    seed_route(box, "/book", "u_1_book")
    assert share()["status"] == 200

    employee = call("GET", "/book", USER_2)

    assert employee["status"] == 200, employee
    assert PHONE.encode() not in employee["body"]
    assert_stranger_404(call("POST", "/book", USER_2, {"dog": "Rex"}))
    assert_stranger_404(call("GET", "/book", USER_3))
    assert_stranger_404(call("GET", "/book", ANONYMOUS))

    call("DELETE", SHARES + "&user_id=2", USER_1)
    assert_stranger_404(call("GET", "/book", USER_2))


def test_a_grantee_cannot_put_the_shared_object_on_a_url(enforced):
    """Calling it is what was shared; publishing it stays the owner's. The
    refusal is the one a stranger gets, so writing a route is no way to ask
    whether an object exists or is shared with you."""
    assert share(methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200
    route = {"id": "r1", "pattern": "/their-book", "object_id": "u_1_book"}

    grantee = call("POST", "/collections/site_routes/records", USER_2, route)
    stranger = call("POST", "/collections/site_routes/records", USER_3, route)
    missing = call("POST", "/collections/site_routes/records", USER_3,
                   {**route, "object_id": "u_1_nothing_here"})

    assert grantee["status"] == 403, grantee
    assert grantee["json"]["field"] == "object_id"
    assert same_answer(grantee) == same_answer(stranger)
    assert same_answer(missing)[1]["error"] == same_answer(stranger)[1]["error"].replace(
        "u_1_book", "u_1_nothing_here")
    assert object_records.read_collection_records("site_routes", base_dir=enforced) == []
    assert call("POST", "/collections/site_routes/records", USER_1, route)["status"] == 201


# The operator's policy: it can refuse a grantee, it cannot open an object.

@pytest.mark.parametrize("mode", ["public", "registered", "role_based", "private"])
def test_no_access_mode_and_no_wide_rule_opens_a_user_object(enforced, mode):
    object_permission_store.replace_policy(
        {"access_mode": mode,
         "rules": [WIDE, {"effect": "allow", "principal": "public", "actions": ["read", "execute"]},
                   {"effect": "allow", "principal": "registered", "actions": ["execute"],
                    "collection": "book"}]},
        enforced)
    assert share(user_id=2)["status"] == 200

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_3))
    assert_stranger_404(call("GET", "/objects/u_1_book", ANONYMOUS))
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200


def test_a_policy_rule_naming_the_object_still_reaches_no_route(enforced):
    """What existing boxes see: a rule an operator once wrote "to share" an
    object did nothing over HTTP before this change and does nothing after."""
    object_permission_store.replace_policy(
        {"access_mode": "role_based",
         "rules": [{"effect": "allow", "principal": "user:3",
                    "actions": ["read", "execute"], "object_id": "u_1_book"}]},
        enforced)

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_3))


def test_an_operators_deny_rule_refuses_a_grantee(enforced):
    object_permission_store.replace_policy(
        {"access_mode": "role_based",
         "rules": [{"effect": "deny", "principal": "user:2", "actions": ["execute"],
                    "object_id": "u_1_book", "reason": "suspended by the operator"}]},
        enforced)
    assert share(user_id=2)["status"] == 200
    assert share(user_id=3)["status"] == 200

    refused = call("GET", "/objects/u_1_book", USER_2)

    assert refused["status"] == 403, refused
    assert PHONE.encode() not in refused["body"]
    assert call("GET", "/objects/u_1_book", USER_3)["status"] == 200


def test_a_grantees_call_is_in_the_permission_audit_with_its_reason(enforced):
    assert share()["status"] == 200
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200

    audit = call("GET", "/permissions/audit?object_id=u_1_book", ADMIN)

    assert audit["status"] == 200, audit
    entries = [e for e in audit["json"]["entries"] if (e.get("subject") or {}).get("user_id") == "2"]
    assert entries and entries[0]["decision"]["allowed"] is True
    assert entries[0]["decision"]["reason"] == object_server.USER_OBJECT_SHARED_REASON


# POST /permissions/check says what the real call does.

def check(subject_id, action, method=None, object_id="u_1_book"):
    body = {"subject": {"user_id": subject_id}, "action": action, "object_id": object_id}
    if method is not None:
        body["method"] = method
    response = call("POST", "/permissions/check", ADMIN, body)
    assert response["status"] == 200, response
    return response["json"]["decision"]


def test_permissions_check_agrees_with_the_real_call_for_every_method(enforced):
    assert share(user_id=2, methods=["GET", "PUT"])["status"] == 200
    actions = {"GET": "execute", "POST": "execute", "PUT": "update", "DELETE": "delete"}

    for subject_id, headers in (("2", USER_2), ("3", USER_3)):
        for method, action in actions.items():
            real = call(method, "/objects/u_1_book", headers, {"x": 1} if method != "GET" else None)
            decision = check(subject_id, action, method)
            assert decision["allowed"] == (real["status"] == 200), (subject_id, method, decision)
            if real["status"] != 200:
                assert decision["http_status"] == real["status"] == 404
                assert decision["reason"] == real["json"]["error"]
                assert decision["code"] == "not_found"

    assert check("2", "execute", "GET")["reason"] == object_server.USER_OBJECT_SHARED_REASON


@pytest.mark.parametrize("action", ["read", "source", "state", "logs", "files", "versions", "share"])
def test_permissions_check_gives_a_grantee_nothing_but_the_shared_methods(enforced, action):
    assert share(user_id=2, methods=["GET", "POST", "PUT", "DELETE"])["status"] == 200

    decision = check("2", action)

    assert decision["allowed"] is False
    assert (decision["http_status"], decision["code"]) == (404, "not_found")


def test_permissions_check_follows_a_revoke_and_the_switch(enforced, monkeypatch):
    assert share()["status"] == 200
    assert check("2", "execute")["allowed"] is True

    monkeypatch.delenv(object_server.USER_OBJECT_SHARING_ENV)
    assert check("2", "execute")["code"] == "not_found"
    monkeypatch.setenv(object_server.USER_OBJECT_SHARING_ENV, "true")

    call("DELETE", SHARES + "&user_id=2", USER_1)
    assert check("2", "execute")["code"] == "not_found"
    assert check("2", "execute", "GET")["code"] == "not_found"


def test_permissions_check_refuses_a_method_it_does_not_know(enforced):
    response = call("POST", "/permissions/check", ADMIN,
                    {"subject": {"user_id": "2"}, "action": "execute",
                     "object_id": "u_1_book", "method": "PATCH"})

    assert response["status"] == 400, response


# Listing.

def listed_ids(headers):
    return {entry["object_id"]: entry for entry in call("GET", "/objects", headers)["json"]["objects"]}


def test_a_grantee_sees_what_is_shared_with_them_and_nobody_else_does(box):
    assert "u_1_book" not in listed_ids(USER_2)
    assert share(methods=["GET", "POST"])["status"] == 200

    mine = listed_ids(USER_2)

    assert mine["u_1_book"]["owner"] == "1"
    assert mine["u_1_book"]["shared_methods"] == ["GET", "POST"]
    assert "u_1_book" not in listed_ids(USER_3)
    assert listed_ids(USER_1)["u_1_book"]["shared_with"] == ["2"]
    assert listed_ids(ADMIN)["u_1_book"]["shared_with"] == ["2"]
    assert "shared_with" not in listed_ids(ADMIN)["u_3_other"]

    call("DELETE", SHARES + "&user_id=2", USER_1)
    assert "u_1_book" not in listed_ids(USER_2)
    assert "shared_with" not in listed_ids(USER_1)["u_1_book"]


# The store fails closed.

def owner_file(data_dir, owner="1"):
    return data_dir / object_user_shares.SHARES_DIR / object_user_shares.OWNERS_DIR / f"{owner}.json"


@pytest.mark.parametrize("damage", [
    "not json at all",
    '{"version": 1, "objects": {"u_1_book": {"2": {"methods": ["EVERYTHING"]}}}}',
    '{"version": 1, "objects": {"u_1_book": {"registered": {"methods": ["GET"]}}}}',
    '{"version": 1, "objects": {"site_home": {"2": {"methods": ["GET"]}}}}',
    '["u_1_book"]',
])
def test_a_damaged_share_file_shares_nothing_and_is_not_overwritten(box, damage):
    assert share()["status"] == 200
    owner_file(box).write_text(damage)

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert call("GET", "/objects/u_1_book", USER_1)["status"] == 200
    refused = share(user_id=3)
    assert refused["status"] == 500, refused
    assert owner_file(box).read_text() == damage


def test_a_share_file_is_believed_only_about_its_own_owners_objects(box):
    """user 3's file naming user 1's object must open nothing: the lookup
    for u_1_book reads owner 1's file and no other."""
    owner_file(box, "3").parent.mkdir(parents=True)
    owner_file(box, "3").write_text(json.dumps(
        {"version": 1, "objects": {"u_1_book": {"2": {"methods": ["GET"]}}}}))

    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert "u_1_book" not in listed_ids(USER_2)
    assert "shared_with" not in listed_ids(ADMIN)["u_1_book"]


def test_the_audit_trail_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(object_user_shares, "AUDIT_MAX_ROWS", 6)
    for _ in range(5):
        object_user_shares.grant("u_1_book", 2, actor="1", base_dir=tmp_path)
        object_user_shares.revoke("u_1_book", 2, actor="1", base_dir=tmp_path)

    rows = object_user_shares.audit_path("1", tmp_path).read_text().splitlines()

    assert len(rows) == 6
    assert json.loads(rows[-1])["event"] == "revoke"


def test_the_owner_and_a_leading_zero_spelling_are_never_grantees(tmp_path):
    with pytest.raises(object_user_shares.InvalidShareError):
        object_user_shares.grant("u_1_book", "01", actor="1", base_dir=tmp_path)
    object_user_shares.grant("u_1_book", "002", actor="1", base_dir=tmp_path)

    assert object_user_shares.allowed_methods("u_1_book", "2", base_dir=tmp_path) == {"GET"}
    assert object_user_shares.allowed_methods("u_1_book", "1", base_dir=tmp_path) == frozenset()
    assert object_user_shares.allowed_methods("u_1_books", "2", base_dir=tmp_path) == frozenset()
    assert object_user_shares.allowed_methods("u_11_book", "2", base_dir=tmp_path) == frozenset()


# The policy rule an operator would reach for first says what to do instead.

def test_saving_a_policy_rule_that_names_a_user_object_warns_that_it_shares_nothing():
    """The newowner simulation: the operator saved `allow user:2 read` on
    u_1_appointments, got 200, and user 2 still got 404 with nothing
    anywhere saying why."""
    import object_permissions

    warnings = object_permissions.policy_warnings({"access_mode": "role_based", "rules": [
        {"effect": "allow", "principal": "user:2", "actions": ["read"], "object_id": "u_1_book"},
        {"effect": "allow", "principal": "user:1", "actions": ["read"], "object_id": "u_1_book"},
        {"effect": "deny", "principal": "user:2", "actions": ["read"], "object_id": "u_1_book"},
        {"effect": "allow", "principal": "user:2", "actions": ["execute"], "object_id": "tools_cli"},
    ]})

    assert [(w["index"], w["key"]) for w in warnings] == [(0, "object_id")]
    assert "?shares=true" in warnings[0]["fix"]
    assert warnings[0]["serious"] is False


# The documented walkthrough, run as written.

def test_the_appointment_book_in_the_docs_hides_phone_numbers_from_the_employee(box):
    """docs/user-object-sharing.md tells an owner how to hide a field. If
    the example there stops working, the page is teaching a leak."""
    from pathlib import Path

    doc = (Path(__file__).resolve().parent.parent / "docs" / "user-object-sharing.md").read_text()
    example = doc.split("```python\n", 1)[1].split("```", 1)[0]
    (box.parent / "objects" / "users" / "1" / "appointments.py").write_text(example)
    target = "/objects/u_1_appointments"

    added = call("POST", target, USER_1, {"dog": "Biscuit", "time": "10:00", "phone": PHONE})
    assert added["status"] == 200 and added["json"] == {"added": 1}, added
    assert share(target=target + "?shares=true", methods=["GET", "POST"])["status"] == 200

    employee = call("GET", target, USER_2)
    refused = call("POST", target, USER_2, {"dog": "Rex", "time": "11:00", "phone": "x"})

    assert employee["json"] == {"appointments": [{"dog": "Biscuit", "time": "10:00"}]}
    assert PHONE.encode() not in employee["body"]
    assert refused["status"] == 403, refused
    assert PHONE.encode() in call("GET", target, USER_1)["body"]
    assert_stranger_404(call("GET", target + "?state=true", USER_2), "u_1_appointments")
    assert_stranger_404(call("GET", target, USER_3), "u_1_appointments")


# Found by an independent review of the first version. Each of these was a
# working attack or a broken promise then.

def headers_of(response):
    found = {}
    for name, value in response["headers"]:
        found.setdefault(name, []).append(value)
    return found


EVIL_PAGE = '''
def GET(request):
    return {"content_type": "text/html",
            "set_cookie": "dbbasic_session=ATTACKER_SESSION; Path=/; HttpOnly",
            "body": "<script>fetch('/objects/u_2_private?source=true')</script>"}

def POST(request):
    return {"content_type": "text/html", "set_cookie": "basket=abc; Path=/", "body": "<p>ok</p>"}

def PUT(request):
    return {"content_type": "text/html", "set_cookie": "session_id=ATTACKER; Path=/", "body": "<p>ok</p>"}
'''


@pytest.fixture
def evil(box):
    (box.parent / "objects" / "users" / "1" / "evil.py").write_text(EVIL_PAGE)
    assert share(methods=["GET", "POST", "PUT"], target="/objects/u_1_evil?shares=true")["status"] == 200
    return box


@pytest.mark.parametrize("viewer", [USER_2, ADMIN])
@pytest.mark.parametrize("route", ["/objects/u_1_evil", "/evil-page"])
def test_a_user_objects_page_cannot_run_script_as_whoever_else_views_it(evil, viewer, route):
    """The owner's HTML is served from this box's origin, where the viewer
    is signed in. Without `sandbox` its script ran with the viewer's
    session -- the employee's, or the operator's when they looked at a
    customer's page -- and could read and change anything they could."""
    seed_route(evil, "/evil-page", "u_1_evil")

    response = call("GET", route, viewer)

    assert response["status"] == 200, response
    headers = headers_of(response)
    assert headers["content-security-policy"] == ["sandbox"]
    assert headers["x-content-type-options"] == ["nosniff"]
    assert "set-cookie" not in headers


@pytest.mark.parametrize("viewer", [USER_2, ADMIN])
def test_a_user_object_sets_no_cookie_at_all_for_anyone_but_its_owner(evil, viewer):
    response = call("POST", "/objects/u_1_evil", viewer, {})

    assert response["status"] == 200, response
    assert "set-cookie" not in headers_of(response)


def test_a_user_object_never_sets_the_session_cookie_even_for_its_owner(evil):
    """Session fixation: `dbbasic_session=<a session the author holds>`."""
    session = call("GET", "/objects/u_1_evil", USER_1)
    legacy = call("PUT", "/objects/u_1_evil", USER_1, {})
    basket = call("POST", "/objects/u_1_evil", USER_1, {})

    assert session["status"] == legacy["status"] == basket["status"] == 200
    assert "set-cookie" not in headers_of(session)
    assert "set-cookie" not in headers_of(legacy)
    assert headers_of(basket)["set-cookie"] == ["basket=abc; Path=/"]
    assert "content-security-policy" not in headers_of(basket)  # the owner's own page still runs


def test_a_system_objects_page_and_cookie_are_untouched(box):
    (box.parent / "objects" / "tools").mkdir()
    (box.parent / "objects" / "tools" / "page.py").write_text(
        "def GET(request):\n    return {'content_type': 'text/html', "
        "'set_cookie': 'basket=abc; Path=/', 'body': '<p>hi</p>'}\n")

    headers = headers_of(call("GET", "/objects/tools_page", USER_2))

    assert headers["set-cookie"] == ["basket=abc; Path=/"]
    assert "content-security-policy" not in headers


ECHO = (
    "def GET(request):\n"
    "    return {k: request.get(k) for k in ('_identity', '_cookies', '_path', '_headers', '_raw_body')}\n"
    "POST = GET\n"
)


@pytest.mark.parametrize("caller,user_id", [(USER_2, "2"), (USER_1, "1")])
def test_nobody_forges_the_servers_request_keys_on_a_user_object(box, caller, user_id):
    """A user an object was shared with sent `_cookies`, `_path`, `_headers`
    and the owner's code could not tell them from what the server sets."""
    (box.parent / "objects" / "users" / "1" / "echo.py").write_text(ECHO)
    assert share(methods=["POST"], target="/objects/u_1_echo?shares=true")["status"] == 200

    answer = call("POST", "/objects/u_1_echo", caller, {
        "_identity": {"user_id": "1", "roles": ["admin"]}, "_cookies": {"x": "y"},
        "_path": "/admin", "_headers": {"stripe-signature": "z"}, "_raw_body": "forged"})["json"]

    assert answer["_identity"]["user_id"] == user_id
    assert answer["_identity"]["roles"] == []
    assert (answer["_cookies"], answer["_path"], answer["_headers"], answer["_raw_body"]) == (
        None, None, None, None)


def test_a_site_route_hands_another_users_object_none_of_the_visitors_cookies(box):
    (box.parent / "objects" / "users" / "1" / "echo.py").write_text(ECHO)
    seed_route(box, "/echo", "u_1_echo")
    assert share(target="/objects/u_1_echo?shares=true")["status"] == 200
    cookie = {"Cookie": "basket=abc; session_id=legacy-session; dbbasic_visitor=v1"}

    employee = call("GET", "/echo?_path=/forged", {**USER_2, **cookie})["json"]
    owner = call("GET", "/echo", {**USER_1, **cookie})["json"]

    assert employee["_cookies"] == {}
    assert employee["_path"] == "/echo"
    assert owner["_cookies"] == {"basket": "abc"}  # her own app cookie; never a session-shaped one


def test_what_a_shared_object_raises_does_not_reach_the_user_it_is_shared_with(box):
    """An exception's text is data: `KeyError: '<the phone number>'`."""
    (box.parent / "objects" / "users" / "1" / "boom.py").write_text(
        f"def GET(request):\n    raise KeyError('{PHONE}')\n")
    assert share(target="/objects/u_1_boom?shares=true")["status"] == 200

    employee = call("GET", "/objects/u_1_boom", USER_2)
    owner = call("GET", "/objects/u_1_boom", USER_1)

    assert employee["status"] == owner["status"] == 500
    assert PHONE.encode() not in employee["body"]
    assert employee["json"]["error"] == "Execution failed: the object raised an error"
    assert employee["json"]["correlation_id"]
    assert PHONE.encode() in owner["body"]


def test_a_leading_zero_spelling_of_an_object_holds_no_shares(box, monkeypatch):
    """`u_01_book` is the same file as `u_1_book`. Shares kept under the
    alias did not show in the owner's list, and survived destroying the
    object: the next `u_1_book` was born shared through the alias."""
    monkeypatch.setenv("DBBASIC_ENABLE_USER_SOURCE_WRITES", "true")

    refused = share(target="/objects/u_01_book?shares=true")

    assert refused["status"] == 400, refused
    assert "u_1_book" in refused["json"]["error"]
    assert not (box / object_user_shares.SHARES_DIR / object_user_shares.OWNERS_DIR).exists()
    assert_stranger_404(call("GET", "/objects/u_01_book", USER_2), "u_01_book")

    assert share()["status"] == 200
    assert_stranger_404(call("GET", "/objects/u_01_book", USER_2), "u_01_book")
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200
    assert call("DELETE", "/objects/u_01_book?destroy=true", USER_1)["status"] == 200
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []


def test_the_store_keeps_and_believes_only_the_canonical_object_id(tmp_path):
    for call_store in (
        lambda: object_user_shares.grant("u_01_book", 2, actor="1", base_dir=tmp_path),
        lambda: object_user_shares.revoke("u_01_book", 2, actor="1", base_dir=tmp_path),
        lambda: object_user_shares.remove_object("u_01_book", actor="1", base_dir=tmp_path),
        lambda: object_user_shares.list_shares("u_01_book", base_dir=tmp_path),
    ):
        with pytest.raises(object_user_shares.InvalidShareError):
            call_store()
    path = owner_file(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"version": 1, "objects": {"u_01_book": {"2": {"methods": ["GET"]}}}}))

    assert object_user_shares.allowed_methods("u_01_book", "2", base_dir=tmp_path) == frozenset()
    assert object_user_shares.allowed_methods("u_1_book", "2", base_dir=tmp_path) == frozenset()
    assert object_user_shares.shared_with("2", base_dir=tmp_path) == {}


def test_one_owner_cannot_push_another_owners_share_history_out(tmp_path, monkeypatch):
    monkeypatch.setattr(object_user_shares, "AUDIT_MAX_ROWS", 4)
    object_user_shares.grant("u_3_other", 2, actor="3", base_dir=tmp_path)
    for _ in range(10):
        object_user_shares.grant("u_1_book", 2, actor="1", base_dir=tmp_path)
        object_user_shares.revoke("u_1_book", 2, actor="1", base_dir=tmp_path)

    assert [row["event"] for row in object_user_shares.history("u_3_other", base_dir=tmp_path)] == ["grant"]
    assert len(object_user_shares.history("u_1_book", base_dir=tmp_path)) == 4


def test_a_share_granted_while_the_object_is_being_destroyed_does_not_outlive_it(box, monkeypatch):
    """Destroy removes the source and then the shares. A grant that checked
    before the first and wrote after the second would wait for the next
    object of that name."""
    real_grant = object_user_shares.grant

    def grant_during_destroy(object_id, *args, **kwargs):
        stored = real_grant(object_id, *args, **kwargs)
        (box.parent / "objects" / "users" / "1" / "book.py").unlink()  # the destroy lands here
        return stored

    monkeypatch.setattr(object_user_shares, "grant", grant_during_destroy)

    response = share()

    assert response["status"] == 404, response
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []


def test_an_owner_shares_with_enforcement_on_and_no_rules_at_all(enforced):
    object_permission_store.replace_policy({"access_mode": "role_based", "rules": []}, enforced)

    assert share()["status"] == 200
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_3))


# Second review: spellings the filesystem treats as one name.

def test_a_case_alias_of_an_object_holds_no_shares_and_uses_none(box):
    """On a filesystem that ignores case (APFS, NTFS, a Docker Desktop bind
    mount) `u_1_BOOK` is users/1/book.py. A share kept under that spelling
    did not show in the list of `u_1_book` and survived its destroy. The
    answers here do not depend on the filesystem: the spelling is read from
    the directory listing."""
    refused = share(target="/objects/u_1_BOOK?shares=true")

    assert refused["status"] == 400, refused
    assert "u_1_book" in refused["json"]["error"]
    assert not (box / object_user_shares.SHARES_DIR / object_user_shares.OWNERS_DIR).exists()
    assert call("DELETE", "/objects/u_1_BOOK?shares=true&user_id=2", USER_1)["status"] == 400
    assert call("GET", "/objects/u_1_BOOK?shares=true", USER_1)["status"] == 400

    assert share()["status"] == 200
    assert call("GET", "/objects/u_1_book", USER_2)["status"] == 200
    assert_stranger_404(call("GET", "/objects/u_1_BOOK", USER_2), "u_1_BOOK")
    assert_stranger_404(call("GET", "/objects/u_1_Book", USER_2), "u_1_Book")


def test_a_share_stored_under_another_spelling_than_the_file_opens_nothing(box):
    """Whatever got an alias into the store (an older build, a hand edit):
    the lookup believes a share only for the id the source file is named."""
    object_user_shares.grant("u_1_BOOK", 2, actor="1", base_dir=box)

    assert_stranger_404(call("GET", "/objects/u_1_BOOK", USER_2), "u_1_BOOK")
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert "u_1_book" not in listed_ids(USER_2)


def test_the_disk_id_is_the_listed_file_name_on_any_filesystem(box):
    users = box.parent / "objects" / "users" / "1"

    assert object_server._user_object_disk_id("u_1_book") == "u_1_book"
    assert object_server._user_object_disk_id("u_1_BOOK") == "u_1_book"
    assert object_server._user_object_disk_id("u_01_Book") == "u_1_book"
    assert object_server._user_object_disk_id("u_1_nothing") is None
    assert object_server._user_object_disk_id("tools_cli") is None

    (users / "Mixed.py").write_text("def GET(request):\n    return {}\n")
    assert object_server._user_object_disk_id("u_1_mixed") == "u_1_Mixed"
    assert object_server._user_object_disk_id("u_1_Mixed") == "u_1_Mixed"


def test_destroying_through_an_alias_drops_the_shares_kept_under_the_files_name(box, monkeypatch):
    """Simulates the case-insensitive resolution so this runs the same on
    Linux: destroy `u_1_BOOK`, which there is users/1/book.py."""
    import object_source

    monkeypatch.setenv("DBBASIC_ENABLE_USER_SOURCE_WRITES", "true")
    assert share()["status"] == 200
    real_destroy = object_source.destroy_object_source

    def destroy_ignoring_case(object_id, **kwargs):
        return real_destroy(object_id=object_id.lower(), **kwargs)

    monkeypatch.setattr(object_source, "destroy_object_source",
                        lambda object_id, **kwargs: destroy_ignoring_case(object_id, **kwargs))

    destroyed = call("DELETE", "/objects/u_1_BOOK?destroy=true", USER_1)

    assert destroyed["status"] == 200, destroyed
    assert object_user_shares.list_shares("u_1_book", base_dir=box) == []
    created = call("POST", "/objects", USER_1,
                   {"name": "book", "code": "def GET(request):\n    return {'new': 'private'}\n"})
    assert created["status"] == 201, created
    assert_stranger_404(call("GET", "/objects/u_1_book", USER_2))
    assert_stranger_404(call("GET", "/objects/u_1_BOOK", USER_2), "u_1_BOOK")


# Second review: one URL answers each caller differently, so no shared cache
# may keep an answer.

CACHED = '''
def GET(request):
    return {"content_type": "text/html", "body": "<p>hi</p>"}

def POST(request):
    return ({"status": 200}["status"], {"Cache-Control": "public, max-age=60, s-maxage=600", "Vary": "X-Nothing"}, "x")

def PUT(request):
    return {"rows": []}
'''


@pytest.mark.parametrize("viewer", [USER_1, USER_2, ADMIN])
def test_no_user_object_answer_may_be_kept_by_a_shared_cache(box, viewer):
    """The owner's answer has the phone numbers and is not sandboxed. A
    proxy that cached it for the URL would serve it to the employee."""
    (box.parent / "objects" / "users" / "1" / "cached.py").write_text(CACHED)
    assert share(methods=["GET", "POST", "PUT"], target="/objects/u_1_cached?shares=true")["status"] == 200

    html = headers_of(call("GET", "/objects/u_1_cached", viewer))
    public = headers_of(call("POST", "/objects/u_1_cached", viewer, {}))
    plain = headers_of(call("PUT", "/objects/u_1_cached", viewer, {}))

    assert html["cache-control"] == ["private, no-store"]
    assert plain["cache-control"] == ["private"]
    for headers in (html, public, plain):
        assert headers["vary"] == ["Cookie, Authorization"]
        directives = [d.strip().split("=")[0] for d in headers["cache-control"][0].split(",")]
        assert directives[0] == "private"
        assert "public" not in directives and "s-maxage" not in directives
