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


@pytest.mark.parametrize("mode", ["down", "oversized", "not_json", "redirect"])
def test_broken_verify_service_authenticates_nobody(box, stub, mode):
    """Any failure upstream is 'not signed in' -- never a principal, never admin."""
    stub.mode = mode
    status, _, _ = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 401
    status, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert payload["subject"]["user_id"] is None
    assert "admin" not in payload["subject"]["roles"]


def test_slow_verify_service_times_out_to_not_authenticated(stub):
    stub.mode = "slow"
    source = object_identity_sources.HttpVerifySource(url=stub.url, timeout=0.3)
    assert source.resolve({"authorization": "Token tok-user-1"}) is None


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
    now[0] += 59
    source.resolve(good)
    assert stub.calls == 1
    now[0] += 2  # past 60 s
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
    assert rows["system_ping"]["owner"] == "system"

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
