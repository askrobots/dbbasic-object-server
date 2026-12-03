"""External identity sources (object_identity_sources) and per-user objects.

A Django REST Framework client app calls this server with `Authorization: Token <DRF
token>` and expects POST /objects to make `u_<its user id>_<name>`. These
tests run a tiny verify stub on 127.0.0.1 (no network) standing in for
the app's /api/auth/verify/, and check the two claims that matter most:
an upstream can never make anyone admin here, and one user cannot read,
run, change, destroy -- or even detect -- another user's object.
"""
from __future__ import annotations

import http.server
import json
import threading
import time

import pytest

import object_identity_sources
import object_server
from tests.test_object_server import (
    TEST_ADMIN_TOKEN,
    auth_headers,
    request,
)

TOKENS = {
    "tok-user-1": {"user_id": 1, "username": "alice"},
    "tok-user-2": {"user_id": "2", "username": "bob"},
    "tok-staff": {"user_id": 3, "username": "root", "is_staff": True, "is_superuser": True,
                  "roles": ["admin", "superuser", "editor"]},
    "tok-not-numeric": {"user_id": "alice", "username": "alice"},
    "tok-bool": {"user_id": True},
}


class _Stub:
    """A verify endpoint with switchable misbehaviour, counting its calls."""

    def __init__(self):
        self.mode = "ok"
        self.calls = 0
        self.seen_authorization: list[str] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def do_GET(self):
                stub.calls += 1
                auth = self.headers.get("Authorization", "")
                stub.seen_authorization.append(auth)
                if stub.mode == "slow":
                    time.sleep(1.5)
                if stub.mode == "down":
                    self.send_response(503)
                    self.end_headers()
                    return
                if stub.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.end_headers()
                    return
                if stub.mode == "oversized":
                    body = json.dumps({"user_id": 1, "pad": "x" * 200_000}).encode()
                elif stub.mode == "not_json":
                    body = b"<html>hello</html>"
                elif stub.mode in {"html_type", "json_charset"}:
                    body = json.dumps({"user_id": 1}).encode()
                    ctype = (
                        "text/html" if stub.mode == "html_type"
                        else "application/json; charset=utf-8"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                else:
                    scheme, _, token = auth.partition(" ")
                    payload = TOKENS.get(token) if scheme == "Token" else None
                    if payload is None:
                        self.send_response(401)
                        self.send_header("Content-Type", "application/json")
                        self.end_headers()
                        self.wfile.write(b'{"detail": "Invalid token."}')
                        return
                    body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/auth/verify/"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def stub():
    server = _Stub()
    try:
        yield server
    finally:
        server.close()


@pytest.fixture
def box(tmp_path, monkeypatch, stub):
    """A server with an admin token, the verify URL set, user writes on."""
    root = tmp_path / "objects"
    data_dir = tmp_path / "data"
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", TEST_ADMIN_TOKEN)
    monkeypatch.setenv("DBBASIC_ENABLE_SOURCE_WRITES", "true")
    monkeypatch.setenv(object_server.USER_SOURCE_WRITES_ENV, "true")
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, stub.url)
    # Fresh source (and cache) per test.
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
    (root / "system").mkdir(parents=True)
    (root / "system" / "ping.py").write_text("def GET(request):\n    return {'pong': True}\n")
    return root


def tok(name):
    return [("authorization", f"Token {name}")]


# --- the identity source itself ---------------------------------------------


def test_valid_q9_token_resolves_to_that_user(box):
    status, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert status == 200
    assert payload["subject"]["user_id"] == "1"
    assert payload["auth"]["method"] == "identity_source:http_verify"


def test_invalid_token_is_not_authenticated(box):
    status, _, payload = request("/identity", headers=tok("tok-unknown"))
    assert payload["subject"]["user_id"] is None
    status, _, _ = request("/objects", query_string="format=json", headers=tok("tok-unknown"))
    assert status == 401


@pytest.mark.parametrize("mode", ["down", "oversized", "redirect"])
def test_unreachable_verify_service_is_503_never_anonymous(box, stub, mode):
    """We could not check the credential: say so, never guess or go anonymous."""
    stub.mode = mode
    status, headers, payload = request(
        "/objects", query_string="format=json", headers=tok("tok-user-1")
    )
    assert status == 503
    assert dict(headers).get(b"retry-after")
    assert payload["status"] == "error"
    status, _, _ = request("/identity", headers=tok("tok-user-1"))
    assert status == 503


def test_non_json_verify_answer_authenticates_nobody(box, stub):
    stub.mode = "not_json"
    status, _, _ = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 401
    _, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert payload["subject"]["user_id"] is None


def test_slow_verify_service_times_out_to_unavailable(stub):
    stub.mode = "slow"
    source = object_identity_sources.HttpVerifySource(url=stub.url, timeout=0.3)
    with pytest.raises(object_identity_sources.IdentityUnavailable):
        source.resolve({"authorization": "Token tok-user-1"})


def test_non_numeric_or_boolean_user_id_is_rejected(box):
    for name in ("tok-not-numeric", "tok-bool"):
        _, _, payload = request("/identity", headers=tok(name))
        assert payload["subject"]["user_id"] is None, name


def test_upstream_staff_and_admin_roles_never_make_an_admin(box):
    _, _, payload = request("/identity", headers=tok("tok-staff"))
    assert payload["subject"]["user_id"] == "3"
    assert payload["subject"]["roles"] == ["editor"]
    # Not the operator: the full listing and system-object writes stay closed.
    status, _, listing = request("/objects", headers=tok("tok-staff"))
    assert status == 200
    assert all(obj["owner"] in {"system", "3"} for obj in listing["objects"])
    status, _, _ = request(
        "/objects/system_ping", method="PUT", query_string="source=true",
        body=json.dumps({"code": "def GET(r):\n    return 1\n"}).encode(),
        headers=tok("tok-staff"),
    )
    assert status == 403


def test_cache_positive_and_negative_ttls_and_no_raw_token(stub):
    now = [1000.0]
    source = object_identity_sources.HttpVerifySource(url=stub.url, clock=lambda: now[0])
    good = {"authorization": "Token tok-user-1"}
    bad = {"authorization": "Token tok-nope"}

    assert source.resolve(good).user_id == "1"
    assert source.resolve(good).user_id == "1"
    assert stub.calls == 1  # cached
    now[0] += 29
    source.resolve(good)
    assert stub.calls == 1
    now[0] += 2  # past the 30 s default
    source.resolve(good)
    assert stub.calls == 2

    assert source.resolve(bad) is None
    assert source.resolve(bad) is None
    assert stub.calls == 3  # negative cached
    now[0] += 11  # past 10 s
    source.resolve(bad)
    assert stub.calls == 4

    dumped = repr(source._cache)
    assert "tok-user-1" not in dumped and "tok-nope" not in dumped
    assert all(len(key) == 64 for key in source._cache)


def test_cache_is_bounded(stub):
    source = object_identity_sources.HttpVerifySource(url=stub.url, max_entries=3)
    for i in range(10):
        source.resolve({"authorization": f"Token junk-{i}"})
    assert len(source._cache) <= 3


def test_only_http_urls_are_accepted(monkeypatch):
    with pytest.raises(ValueError):
        object_identity_sources.HttpVerifySource(url="file:///etc/passwd")
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, "ftp://x/verify")
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
    assert object_identity_sources.configured_sources() == ()
    assert object_identity_sources.configuration_error()


def test_a_raising_source_is_skipped_not_trusted():
    class Boom:
        name = "boom"

        def resolve(self, headers):
            raise RuntimeError("upstream exploded")

    class Fixed:
        name = "fixed"

        def resolve(self, headers):
            return object_identity_sources.Principal(user_id="7", source="fixed", roles=("admin", "x"))

    assert object_identity_sources.resolve_principal({}, [Boom()]) is None
    principal = object_identity_sources.resolve_principal({}, [Boom(), Fixed()])
    assert principal.user_id == "7" and principal.roles == ("x",)


def test_admin_token_is_never_forwarded_and_still_wins(box, stub):
    status, _, payload = request("/identity", headers=auth_headers())
    assert payload["auth"]["method"] == "admin_token"
    status, _, listing = request("/objects", headers=auth_headers())
    assert status == 200
    assert stub.calls == 0


def test_no_verify_url_means_no_external_identity(box, monkeypatch, stub):
    monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV)
    _, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert payload["subject"]["user_id"] is None
    assert stub.calls == 0


# --- hardening round: 503, TTL, forget, strictness, duplicates ---------------


def _the_source():
    return object_identity_sources.configured_sources()[0]


def test_saturated_verify_is_503_with_retry_after_not_anonymous(box, stub):
    source = _the_source()
    source._inflight = threading.BoundedSemaphore(1)
    source._inflight.acquire()  # every slot busy
    status, headers, _ = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 503
    assert int(dict(headers)[b"retry-after"]) >= 1
    assert stub.calls == 0
    # No credential, no problem: anonymous requests are unaffected.
    assert request("/health")[0] == 200
    # Admin token never goes near the verify path.
    assert request("/objects", headers=auth_headers())[0] == 200


def test_transport_errors_are_not_cached_users_recover_at_once(box, stub):
    stub.mode = "down"
    assert request("/identity", headers=tok("tok-user-1"))[0] == 503
    assert request("/identity", headers=tok("tok-user-1"))[0] == 503
    assert stub.calls == 2  # not cached as a "no"
    stub.mode = "ok"
    status, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert status == 200 and payload["subject"]["user_id"] == "1"


def test_definite_refusal_is_cached_but_5xx_is_not(stub):
    source = object_identity_sources.HttpVerifySource(url=stub.url)
    assert source.resolve({"authorization": "Token nope"}) is None
    assert source.resolve({"authorization": "Token nope"}) is None
    assert stub.calls == 1
    stub.mode = "down"
    with pytest.raises(object_identity_sources.IdentityUnavailable):
        source.resolve({"authorization": "Token tok-user-1"})
    assert source._cache.keys() == {source.cache_key("Token nope")}


def test_cache_ttl_is_configurable_and_defaults_to_30(monkeypatch, stub):
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, stub.url)
    monkeypatch.delenv(object_identity_sources.POSITIVE_CACHE_ENV, raising=False)
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
    assert _the_source().positive_ttl == 30.0
    monkeypatch.setenv(object_identity_sources.POSITIVE_CACHE_ENV, "5")
    assert _the_source().positive_ttl == 5.0
    monkeypatch.setenv(object_identity_sources.POSITIVE_CACHE_ENV, "garbage")
    assert _the_source().positive_ttl == 30.0


def _forget(body, headers):
    return request(
        "/admin/identity/sources/forget", method="POST",
        body=json.dumps(body).encode(), headers=headers,
    )


def test_forget_endpoint_drops_one_entry_or_all_and_is_admin_only(box, stub):
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] == "1"
    assert request("/identity", headers=tok("tok-user-2"))[2]["subject"]["user_id"] == "2"
    assert stub.calls == 2

    digest = object_identity_sources.HttpVerifySource.cache_key("Token tok-user-1")
    # Not admin: refused, nothing dropped.
    assert _forget({"token_hash": digest}, tok("tok-user-1"))[0] in {401, 403}
    assert _forget({"all": True}, [])[0] in {401, 403}
    request("/identity", headers=tok("tok-user-1"))
    assert stub.calls == 2

    status, _, payload = _forget({"token_hash": digest}, auth_headers())
    assert (status, payload) == (200, {"status": "ok", "forgotten": 1})
    request("/identity", headers=tok("tok-user-1"))
    assert stub.calls == 3  # looked up again
    request("/identity", headers=tok("tok-user-2"))
    assert stub.calls == 3  # the other entry survived

    status, _, payload = _forget({"all": True}, auth_headers())
    assert status == 200 and payload["forgotten"] == 2
    request("/identity", headers=tok("tok-user-2"))
    assert stub.calls == 4


def test_forget_revokes_at_once_when_upstream_has_revoked(box, stub, monkeypatch):
    monkeypatch.setitem(TOKENS, "tok-temp", {"user_id": 9})
    assert request("/identity", headers=tok("tok-temp"))[2]["subject"]["user_id"] == "9"
    monkeypatch.delitem(TOKENS, "tok-temp")
    assert request("/identity", headers=tok("tok-temp"))[2]["subject"]["user_id"] == "9"  # cached
    digest = object_identity_sources.HttpVerifySource.cache_key("Token tok-temp")
    assert _forget({"token_hash": digest}, auth_headers())[0] == 200
    assert request("/identity", headers=tok("tok-temp"))[2]["subject"]["user_id"] is None


def test_forget_rejects_raw_tokens_and_bad_bodies(box):
    for body in (
        {"token": "Token tok-user-1"},
        {"token_hash": "Token tok-user-1"},
        {"token_hash": "A" * 64},
        {},
        {"all": False},
        {"all": True, "token_hash": "a" * 64},
    ):
        status, _, payload = _forget(body, auth_headers())
        assert status == 400, body
        assert "tok-user-1" not in json.dumps(payload)
    assert request("/admin/identity/sources/forget", headers=auth_headers())[0] == 405


def test_forgotten_while_in_flight_is_not_stored(stub):
    source = object_identity_sources.HttpVerifySource(url=stub.url)
    key = source.cache_key("Token tok-user-1")
    generation = source._generation
    source.forget()
    source._store(key, object_identity_sources.Principal("1", "x"), generation)
    assert source._cache == {}


def test_two_authorization_headers_are_refused(box, stub):
    both = [("authorization", "Token tok-user-1"), ("authorization", "Token tok-user-2")]
    for path in ("/identity", "/objects", "/health"):
        status, _, payload = request(path, headers=both)
        assert status == 400, path
        assert "Authorization" in payload["error"]
    # Even when both are the same value, and with the admin token.
    same = [("Authorization", "Token tok-user-1"), ("authorization", "Token tok-user-1")]
    assert request("/identity", headers=same)[0] == 400
    assert request("/objects", headers=auth_headers() + auth_headers())[0] == 400
    assert stub.calls == 0
    assert request("/identity", headers=tok("tok-user-1"))[0] == 200


def test_duplicate_authorization_refused_without_identity_sources(tmp_path, monkeypatch):
    monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, raising=False)
    monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "o"))
    assert request("/objects", headers=[("authorization", "Bearer a"), ("authorization", "Bearer b")])[0] == 400


@pytest.mark.parametrize(
    "answer",
    [
        {"user_id": "007"},
        {"user_id": " 7"},
        {"user_id": "7 "},
        {"user_id": "+7"},
        {"user_id": 0},
        {"user_id": -3},
        {"user_id": 7.0},
        {"user_id": 7, "account_id": "../x"},
        {"user_id": 7, "account_id": "a b"},
        {"user_id": 7, "account_id": 5},
        {"user_id": 7, "account_id": ""},
    ],
)
def test_verify_answer_must_be_canonical(box, monkeypatch, answer):
    monkeypatch.setitem(TOKENS, "tok-odd", answer)
    _, _, payload = request("/identity", headers=tok("tok-odd"))
    assert payload["subject"]["user_id"] is None, answer


def test_canonical_answers_are_accepted(box, monkeypatch):
    monkeypatch.setitem(TOKENS, "tok-a", {"user_id": "7", "account_id": "acct_1"})
    monkeypatch.setitem(TOKENS, "tok-b", {"user_id": 12})
    assert request("/identity", headers=tok("tok-a"))[2]["subject"]["user_id"] == "7"
    assert request("/identity", headers=tok("tok-b"))[2]["subject"]["user_id"] == "12"


def test_verify_answer_must_be_json_content_type(box, stub):
    stub.mode = "html_type"
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None
    stub.mode = "json_charset"
    stub.calls = 0
    assert request("/identity", headers=tok("tok-user-2"))[2]["subject"]["user_id"] == "1"


# --- per-user objects ---------------------------------------------------------

HELLO = "def GET(request):\n    return {'hello': 'v1'}\n"
HELLO2 = "def GET(request):\n    return {'hello': 'v2'}\n"


def _create(name, code, who):
    return request(
        "/objects", method="POST",
        body=json.dumps({"name": name, "code": code}).encode(), headers=tok(who),
    )


def test_user_round_trip_create_run_state_update_versions_destroy(box):
    status, _, payload = _create("hello", HELLO, "tok-user-1")
    assert status == 201
    assert payload["status"] == "ok"
    assert payload["object_id"] == "u_1_hello"
    assert payload["message"] == "Object created: u_1_hello"
    assert (box / "users" / "1" / "hello.py").read_text() == HELLO

    status, _, payload = request("/objects/u_1_hello", headers=tok("tok-user-1"))
    assert (status, payload) == (200, {"hello": "v1"})

    status, _, payload = request("/objects/u_1_hello", query_string="state=true", headers=tok("tok-user-1"))
    assert status == 200 and payload["object_id"] == "u_1_hello"

    status, _, payload = request("/objects/u_1_hello", query_string="source=true", headers=tok("tok-user-1"))
    assert status == 200 and payload["source"] == HELLO

    status, _, payload = request(
        "/objects/u_1_hello", method="PUT", query_string="source=true",
        body=json.dumps({"code": HELLO2, "author": "somebody-else"}).encode(),
        headers=tok("tok-user-1"),
    )
    assert status == 200, payload
    _, _, payload = request("/objects/u_1_hello", headers=tok("tok-user-1"))
    assert payload == {"hello": "v2"}

    status, _, payload = request("/objects/u_1_hello", query_string="versions=true", headers=tok("tok-user-1"))
    assert status == 200
    versions = payload["versions"]
    assert len(versions) >= 2
    # A user cannot sign their change with another name.
    assert {v.get("author") for v in versions} == {"1"}

    status, _, payload = request(
        "/objects/u_1_hello", method="POST",
        body=json.dumps({"action": "rollback", "version_id": 1}).encode(),
        headers=tok("tok-user-1"),
    )
    assert status == 200, payload
    _, _, payload = request("/objects/u_1_hello", headers=tok("tok-user-1"))
    assert payload == {"hello": "v1"}

    status, _, listing = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 200
    rows = {obj["object_id"]: obj for obj in listing["objects"]}
    assert rows["u_1_hello"] == {"object_id": "u_1_hello", "path": "users/1/hello.py", "owner": "1"}
    assert "system_ping" not in rows  # system objects are unlisted unless they say LISTED = True

    status, _, payload = request(
        "/objects/u_1_hello", method="DELETE", query_string="destroy=true", headers=tok("tok-user-1"),
    )
    assert status == 200, payload
    status, _, _ = request("/objects/u_1_hello", headers=tok("tok-user-1"))
    assert status == 404


def test_another_user_cannot_touch_or_detect_a_user_object(box):
    assert _create("hello", HELLO, "tok-user-1")[0] == 201

    attempts = [
        ("GET", "", b""),
        ("GET", "source=true", b""),
        ("GET", "state=true", b""),
        ("GET", "logs=true", b""),
        ("GET", "versions=true", b""),
        ("POST", "", b"{}"),
        ("POST", "", json.dumps({"action": "rollback", "version_id": 1}).encode()),
        ("PUT", "source=true", json.dumps({"code": "def GET(r):\n    return 'pwned'\n"}).encode()),
        ("DELETE", "destroy=true", b""),
    ]
    for method, query, body in attempts:
        real = request("/objects/u_1_hello", method=method, query_string=query, body=body,
                       headers=tok("tok-user-2"))
        ghost = request("/objects/u_1_nothere", method=method, query_string=query, body=body,
                        headers=tok("tok-user-2"))
        assert real[0] == ghost[0] == 404, (method, query, real)
        real_body = dict(real[2], error=None, correlation_id=None)
        ghost_body = dict(ghost[2], error=None, correlation_id=None)
        assert real_body == ghost_body
        assert real[2]["error"].replace("u_1_hello", "X") == ghost[2]["error"].replace("u_1_nothere", "X")

    # Anonymous callers are refused the same way.
    assert request("/objects/u_1_hello")[0] == 404

    # User 2 cannot create into user 1's namespace either.
    status, _, _ = request(
        "/objects", method="POST",
        body=json.dumps({"object_id": "u_1_evil", "code": HELLO}).encode(), headers=tok("tok-user-2"),
    )
    assert status == 403
    status, _, _ = request(
        "/objects", method="POST",
        body=json.dumps({"name": "evil", "owner_user_id": 1, "code": HELLO}).encode(),
        headers=tok("tok-user-2"),
    )
    assert status == 403

    _, _, listing = request("/objects", query_string="format=json", headers=tok("tok-user-2"))
    assert "u_1_hello" not in {obj["object_id"] for obj in listing["objects"]}

    # Untouched, and still the owner's.
    assert (box / "users" / "1" / "hello.py").read_text() == HELLO
    assert request("/objects/u_1_hello", headers=tok("tok-user-1"))[2] == {"hello": "v1"}
    # The operator still sees and runs everything.
    assert request("/objects/u_1_hello", headers=auth_headers())[2] == {"hello": "v1"}


def test_user_writes_flag_off_refuses_create_and_update(box, monkeypatch):
    monkeypatch.setenv(object_server.USER_SOURCE_WRITES_ENV, "false")
    status, _, payload = _create("hello", HELLO, "tok-user-1")
    assert status == 403
    assert object_server.USER_SOURCE_WRITES_ENV in payload["error"]
    assert "sandboxed" in payload["error"]
    assert not (box / "users" / "1").exists()

    # An object the operator put there can still be run, but not rewritten.
    (box / "users" / "1").mkdir(parents=True)
    (box / "users" / "1" / "hello.py").write_text(HELLO)
    assert request("/objects/u_1_hello", headers=tok("tok-user-1"))[2] == {"hello": "v1"}
    status, _, payload = request(
        "/objects/u_1_hello", method="PUT", query_string="source=true",
        body=json.dumps({"code": HELLO2}).encode(), headers=tok("tok-user-1"),
    )
    assert status == 403
    assert object_server.USER_SOURCE_WRITES_ENV in payload["error"]


def test_user_writes_refused_where_user_objects_cannot_run_sandboxed(box, monkeypatch):
    # The flag alone is not enough: the host must be able to sandbox user code.
    import object_sandbox

    monkeypatch.setenv(object_server.USER_SOURCE_WRITES_ENV, "true")
    monkeypatch.setattr(object_sandbox, "isolation_status", lambda: {
        "mode": "landlock", "available": False, "landlock_abi": 4,
        "reason": "user objects need Landlock ABI >= 6 (Linux >= 6.12); this host has Landlock ABI 4",
    })
    status, _, payload = _create("hello", HELLO, "tok-user-1")
    assert status == 403
    assert "sandboxed" in payload["error"]
    assert "Landlock ABI >= 6" in payload["error"]
    assert not (box / "users" / "1").exists()


def test_admin_create_and_source_gate_unchanged(box, monkeypatch):
    status, _, payload = request(
        "/objects", method="POST",
        body=json.dumps({"name": "plain", "code": HELLO}).encode(), headers=auth_headers(),
    )
    assert status == 201 and payload["object_id"] == "plain"
    monkeypatch.setenv("DBBASIC_ENABLE_SOURCE_WRITES", "false")
    status, _, payload = request(
        "/objects", method="POST",
        body=json.dumps({"name": "plain2", "code": HELLO}).encode(), headers=auth_headers(),
    )
    assert status == 403
    assert "DBBASIC_ENABLE_SOURCE_WRITES" in payload["error"]


# --- owners see their own schedules -------------------------------------------


def test_owner_sees_their_schedules_and_nobody_else_does(box):
    import object_schedule

    assert _create("hello", HELLO, "tok-user-1")[0] == 201
    assert _create("other", HELLO, "tok-user-2")[0] == 201
    data_dir = str(box.parent / "data")
    object_schedule.schedule("u_1_hello", "refresh", 120, base_dir=data_dir, now=1000)
    object_schedule.schedule("u_1_hello", "tick", 300, base_dir=data_dir, now=1000)
    object_schedule.schedule("u_2_other", "secret_job", 600, base_dir=data_dir, now=1000)
    # a daemon-recorded failure shows up as last_error
    manager = object_schedule._manager(data_dir)

    def mark(state):
        key = object_schedule.task_key("u_1_hello", "tick")
        row = json.loads(state[key])
        row.update({"last_run": 1300, "run_count": 2, "last_error": "ValueError: boom"})
        state[key] = json.dumps(row)

    manager.modify(mark)

    status, _, payload = request(
        "/objects/u_1_hello", query_string="schedules=true", headers=tok("tok-user-1")
    )
    assert status == 200, payload
    rows = {row["method"]: row for row in payload["schedules"]}
    assert set(rows) == {"refresh", "tick"}
    assert rows["refresh"]["interval_seconds"] == 120
    assert rows["refresh"]["next_run"] == 1120
    assert rows["refresh"]["last_run"] is None and rows["refresh"]["run_count"] == 0
    assert "last_error" not in rows["refresh"]
    assert rows["tick"]["last_error"] == "ValueError: boom"
    assert rows["tick"]["run_count"] == 2
    assert "secret_job" not in json.dumps(payload)

    # user 2 cannot see user 1's schedules, nor tell the object exists
    real = request("/objects/u_1_hello", query_string="schedules=true", headers=tok("tok-user-2"))
    ghost = request("/objects/u_1_nothere", query_string="schedules=true", headers=tok("tok-user-2"))
    assert real[0] == ghost[0] == 404
    assert request("/objects/u_1_hello", query_string="schedules=true")[0] in {401, 403, 404}

    # the operator can
    status, _, payload = request(
        "/objects/u_1_hello", query_string="schedules=true", headers=auth_headers()
    )
    assert status == 200 and len(payload["schedules"]) == 2

    # an object with none says so
    status, _, payload = request(
        "/objects/u_2_other", query_string="schedules=true", headers=tok("tok-user-2")
    )
    assert status == 200
    assert [row["method"] for row in payload["schedules"]] == ["secret_job"]


def test_unknown_or_revoked_api_key_is_never_forwarded_upstream(box, stub):
    """A `dbk_` key is this box's credential, valid or not: it never leaves."""
    status, _, payload = request("/identity", headers=[("authorization", "Bearer dbk_notakey")])
    assert payload["subject"]["user_id"] is None
    status, _, _ = request(
        "/objects", query_string="format=json", headers=[("authorization", "Bearer dbk_notakey")]
    )
    assert status == 401
    assert stub.calls == 0
    assert not any("dbk_" in seen for seen in stub.seen_authorization)


@pytest.mark.parametrize("enforced", [True, False])
def test_token_is_not_forwarded_when_the_session_store_cannot_say_it_is_ours(
    box, stub, monkeypatch, enforced
):
    """An unreadable session store cannot rule out that the token is a local
    session: it stays on the box (503 under enforcement, no credential otherwise)."""
    if enforced:
        monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")

    def unreadable(token):
        raise OSError("sessions.tsv unreadable")

    monkeypatch.setattr(object_server, "_resolve_session_token", unreadable)
    status, _, payload = request("/identity", headers=tok("tok-user-1"))
    if enforced:
        assert status == 503 and payload["code"] == "identity_store_unavailable", payload
    else:
        assert payload["subject"]["user_id"] is None
    # The owner stamp on a record create asks the same question.
    assert object_server._signed_in_user_id({"authorization": "Token tok-user-1"}) is None
    assert stub.calls == 0
