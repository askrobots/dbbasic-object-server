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

AUDIENCE = "box-test.example"
SECRET = "s3cret-shared-between-boxes"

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
        self.seen_headers: list[dict[str, str]] = []
        # What the stub writes in "audience" (None: leave it out).
        self.audience: object = AUDIENCE
        # The shared secret the stub insists on (None: it checks none). A
        # request without it is 403 whatever the token, as an upstream
        # that checks X-DBBASIC-Verify-Secret answers.
        self.expect_secret: str | None = None
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):  # keep test output quiet
                pass

            def do_GET(self):
                stub.calls += 1
                auth = self.headers.get("Authorization", "")
                stub.seen_authorization.append(auth)
                stub.seen_headers.append({k.lower(): v for k, v in self.headers.items()})

                def answer(payload):
                    if stub.audience is None:
                        return dict(payload)
                    return {"audience": stub.audience, **payload}
                if stub.mode == "slow":
                    time.sleep(1.5)
                if stub.expect_secret is not None and (
                    self.headers.get("X-DBBASIC-Verify-Secret") != stub.expect_secret
                ):
                    self.send_response(403)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"detail": "Not allowed."}')
                    return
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
                    body = json.dumps(answer({"user_id": 1, "pad": "x" * 200_000})).encode()
                elif stub.mode == "not_json":
                    body = b"<html>hello</html>"
                elif stub.mode in {"html_type", "json_charset"}:
                    body = json.dumps(answer({"user_id": 1})).encode()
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
                    body = json.dumps(answer(payload)).encode()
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
    monkeypatch.setenv(object_identity_sources.IDENTITY_AUDIENCE_ENV, AUDIENCE)
    monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, raising=False)
    monkeypatch.delenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, raising=False)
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
    source = object_identity_sources.HttpVerifySource(url=stub.url, audience=AUDIENCE, timeout=0.3)
    with pytest.raises(object_identity_sources.IdentityUnavailable):
        source.resolve({"authorization": "Token tok-user-1"})


def test_non_numeric_or_boolean_user_id_is_rejected(box):
    for name in ("tok-not-numeric", "tok-bool"):
        _, _, payload = request("/identity", headers=tok(name))
        assert payload["subject"]["user_id"] is None, name


def test_upstream_staff_and_admin_roles_never_make_an_admin(box, monkeypatch):
    # Even an allowlist that names them does not let admin names through.
    monkeypatch.setenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, "admin,superuser,editor")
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
    source = object_identity_sources.HttpVerifySource(url=stub.url, audience=AUDIENCE, clock=lambda: now[0])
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
    source = object_identity_sources.HttpVerifySource(url=stub.url, audience=AUDIENCE, max_entries=3)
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
        allowed_roles = frozenset({"admin", "x"})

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
    source = object_identity_sources.HttpVerifySource(url=stub.url, audience=AUDIENCE)
    assert source.resolve({"authorization": "Token nope"}) is None
    assert source.resolve({"authorization": "Token nope"}) is None
    assert stub.calls == 1
    stub.mode = "down"
    with pytest.raises(object_identity_sources.IdentityUnavailable):
        source.resolve({"authorization": "Token tok-user-1"})
    assert source._cache.keys() == {source.cache_key("Token nope")}


def test_cache_ttl_is_configurable_and_defaults_to_30(monkeypatch, stub):
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, stub.url)
    monkeypatch.setenv(object_identity_sources.IDENTITY_AUDIENCE_ENV, AUDIENCE)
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
    source = object_identity_sources.HttpVerifySource(url=stub.url, audience=AUDIENCE)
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


# --- transport and mutual trust ---------------------------------------------

ids = object_identity_sources


class _CountingFetch:
    """A fetch that never touches the network; records what it was handed."""

    def __init__(self, payload=None, status=200, ctype="application/json"):
        self.calls = []
        self.payload = payload if payload is not None else {"audience": AUDIENCE, "user_id": 5}
        self.status = status
        self.ctype = ctype

    def __call__(self, url, authorization, timeout, max_bytes, extra_headers=None):
        self.calls.append({"url": url, "authorization": authorization,
                           "headers": dict(extra_headers or {})})
        return self.status, json.dumps(self.payload).encode(), self.ctype


def _env_source(monkeypatch, url, *, secret=None, audience=AUDIENCE):
    monkeypatch.setenv(ids.IDENTITY_VERIFY_URL_ENV, url)
    for env, value in ((ids.IDENTITY_VERIFY_SECRET_ENV, secret), (ids.IDENTITY_AUDIENCE_ENV, audience)):
        if value is None:
            monkeypatch.delenv(env, raising=False)
        else:
            monkeypatch.setenv(env, value)
    monkeypatch.setattr(ids, "_CONFIGURED", None)
    return ids.configured_sources(), ids.configuration_error()


@pytest.mark.parametrize(
    "url",
    [
        "http://auth.example.com/api/auth/verify/",
        "http://192.0.2.10/api/auth/verify/",
        "http://127.0.0.1.example.com/verify/",
        "http://0x7f.1/verify/",
        "http://[::ffff:192.0.2.1]/verify/",
        "https://user:pw@auth.example.com/verify/",
        "https:///verify/",
    ],
)
def test_plain_http_to_a_remote_host_is_refused_at_config(monkeypatch, url):
    sources, error = _env_source(monkeypatch, url, secret=SECRET)
    assert sources == ()
    assert error and ids.IDENTITY_VERIFY_URL_ENV in error
    assert SECRET not in error
    with pytest.raises(ValueError):
        ids.HttpVerifySource(url=url, audience=AUDIENCE, secret=SECRET)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/verify/",
        "http://127.9.8.7/verify/",
        "http://[::1]:8000/verify/",
        "http://localhost:8000/verify/",
        "http://LOCALHOST/verify/",
    ],
)
def test_loopback_may_use_http_and_needs_no_secret(monkeypatch, url):
    sources, error = _env_source(monkeypatch, url)
    assert error is None and len(sources) == 1


def test_a_remote_https_source_needs_the_shared_secret(monkeypatch):
    url = "https://auth.example.com/api/auth/verify/"
    sources, error = _env_source(monkeypatch, url)
    assert sources == () and ids.IDENTITY_VERIFY_SECRET_ENV in error
    sources, error = _env_source(monkeypatch, url, secret="short")
    assert sources == () and ids.IDENTITY_VERIFY_SECRET_ENV in error and "short" not in error
    sources, error = _env_source(monkeypatch, url, secret=SECRET)
    assert error is None and len(sources) == 1
    assert SECRET not in repr(sources[0])


def test_every_source_needs_an_audience(monkeypatch, stub):
    for audience in (None, "", "two words", "../x"):
        sources, error = _env_source(monkeypatch, stub.url, audience=audience)
        assert sources == () and ids.IDENTITY_AUDIENCE_ENV in error, audience


def test_secret_and_audience_are_sent_with_each_verify(stub):
    source = ids.HttpVerifySource(url=stub.url, audience=AUDIENCE, secret=SECRET)
    assert source.resolve({"authorization": "Token tok-user-1"}).user_id == "1"
    [sent] = stub.seen_headers
    assert sent["x-dbbasic-verify-secret"] == SECRET
    assert sent["x-dbbasic-audience"] == AUDIENCE
    assert sent["authorization"] == "Token tok-user-1"


def test_a_remote_source_hands_the_secret_to_fetch():
    fetch = _CountingFetch()
    source = ids.HttpVerifySource(
        url="https://auth.example.com/verify/", audience=AUDIENCE, secret=SECRET, fetch=fetch
    )
    assert source.resolve({"authorization": "Token abc"}).user_id == "5"
    assert fetch.calls[0]["headers"] == {
        ids.VERIFY_SECRET_HEADER: SECRET, ids.AUDIENCE_HEADER: AUDIENCE,
    }


def test_transport_is_checked_again_at_call_time():
    """A source whose url is changed after construction never sends a credential over http."""
    fetch = _CountingFetch()
    source = ids.HttpVerifySource(
        url="https://auth.example.com/verify/", audience=AUDIENCE, secret=SECRET, fetch=fetch
    )
    source.url = "http://auth.example.com/verify/"
    with pytest.raises(ids.IdentityUnavailable):
        source.resolve({"authorization": "Token abc"})
    assert fetch.calls == []
    # The real fetch refuses on its own as well, before opening anything.
    with pytest.raises(ValueError):
        ids._default_fetch("http://auth.example.com/verify/", "Token abc", 1.0, 1024, {})
    # A loopback source whose secret was dropped stays usable; a remote one does not.
    source.url = "https://auth.example.com/verify/"
    source.secret = ""
    with pytest.raises(ids.IdentityUnavailable):
        source.resolve({"authorization": "Token abc"})
    assert fetch.calls == []


@pytest.mark.parametrize("audience", [None, "", "other-box.example", ["box-test.example"], 7])
def test_an_answer_not_addressed_to_this_server_authenticates_nobody(box, stub, audience):
    stub.audience = audience
    _, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert payload["subject"]["user_id"] is None
    status, _, _ = request("/objects", query_string="format=json", headers=tok("tok-user-1"))
    assert status == 401


def test_an_answer_naming_this_server_is_accepted(box, stub):
    stub.audience = AUDIENCE
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] == "1"


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_redirects_are_never_followed(status):
    """The default fetch refuses a redirect (to http or anywhere): not an answer, 503."""

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(status)
            self.send_header("Location", "http://auth.example.com/elsewhere")
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirecting)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = ids.HttpVerifySource(
            url=f"http://127.0.0.1:{server.server_address[1]}/v", audience=AUDIENCE
        )
        with pytest.raises(ids.IdentityUnavailable):
            source.resolve({"authorization": "Token abc"})
    finally:
        server.shutdown()
        server.server_close()


def test_a_refused_source_is_an_error_at_startup_without_the_secret(monkeypatch, capsys):
    _env_source(monkeypatch, "http://auth.example.com/verify/", secret=SECRET)
    object_server._note_identity_sources()
    err = capsys.readouterr().err
    assert "ERROR: Identity source refused" in err and "https://" in err
    assert SECRET not in err


def test_a_good_source_says_nothing_at_startup(monkeypatch, capsys, stub):
    _env_source(monkeypatch, stub.url)
    object_server._note_identity_sources()
    assert "Identity source" not in capsys.readouterr().err


def _status_pages():
    status, _, admin = request("/admin/status", headers=auth_headers())
    assert status == 200, admin
    status, _, permissions = request("/permissions/status", headers=auth_headers())
    assert status == 200, permissions
    return admin, permissions


def test_a_refused_source_is_an_admin_status_alert_without_the_secret(box, monkeypatch):
    """The startup ERROR line used to be the only sign: /admin/status said
    alerts: [] and identity_source_configured: false."""
    _env_source(monkeypatch, "http://auth.example.com/verify/", secret=SECRET)
    admin, permissions = _status_pages()
    [alert] = [a for a in admin["alerts"] if "Identity source refused" in a]
    assert "https://" in alert and "anonymous" in alert and "DBBASIC_IDENTITY_VERIFY_URL" in alert
    assert admin["capabilities"]["identity"]["identity_source_configured"] is False
    assert "https://" in admin["capabilities"]["identity"]["identity_source_refused"]
    assert "https://" in permissions["permissions"]["identity_source_refused"]
    assert any("Identity source refused" in w for w in permissions["warnings"])
    for page in (admin, permissions):
        dumped = json.dumps(page)
        assert SECRET not in dumped and "auth.example.com" not in dumped


def test_a_source_missing_its_audience_is_an_alert_too(box, monkeypatch, stub):
    _env_source(monkeypatch, stub.url, audience=None)
    admin, _ = _status_pages()
    assert any("DBBASIC_IDENTITY_AUDIENCE must be set" in a for a in admin["alerts"])


def test_an_accepted_source_or_none_raises_no_alert(box, monkeypatch, stub):
    for url in (stub.url, None):
        if url is None:
            monkeypatch.delenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV)
            monkeypatch.setattr(object_identity_sources, "_CONFIGURED", None)
        else:
            _env_source(monkeypatch, url)
        admin, permissions = _status_pages()
        assert not any("Identity source" in a for a in admin["alerts"]), admin["alerts"]
        assert admin["capabilities"]["identity"]["identity_source_refused"] is None
        assert permissions["permissions"]["identity_source_refused"] is None
        assert not any("Identity source" in w for w in permissions["warnings"])
        assert admin["capabilities"]["identity"]["identity_source_configured"] is (url is not None)


# --- a remote identity naming a local user -----------------------------------

import object_identity  # noqa: E402
import object_identity_cli  # noqa: E402
import object_ops_log  # noqa: E402


def _data(box):
    return box.parent / "data"


def _collisions(box):
    return object_ops_log.read_events(
        base_dir=_data(box), kind=object_ops_log.AUTH, event="identity_source_collision"
    )


@pytest.fixture
def fresh_ops_throttle(monkeypatch):
    monkeypatch.setattr(object_server, "_IDENTITY_SOURCE_OPS_SEEN", {})


def test_a_remote_identity_naming_an_unlinked_local_user_is_refused(box, stub, fresh_ops_throttle):
    object_identity.create_user({"user_id": "1", "roles": ["editor"]}, base_dir=_data(box))
    _, _, payload = request("/identity", headers=tok("tok-user-1"))
    assert payload["subject"]["user_id"] is None
    assert request("/objects", query_string="format=json", headers=tok("tok-user-1"))[0] == 401
    # Someone else from the same source is unaffected.
    assert request("/identity", headers=tok("tok-user-2"))[2]["subject"]["user_id"] == "2"

    events = _collisions(box)
    assert len(events) == 1  # the second refusal inside a minute is not another row
    [event] = events
    assert event["user_id"] == "1" and event["auth_method"] == "identity_source:http_verify"
    dumped = json.dumps(event)
    assert "tok-user-1" not in dumped
    assert object_identity_sources.HttpVerifySource.cache_key("Token tok-user-1") not in dumped


def test_a_local_user_linked_to_the_source_is_accepted(box, stub):
    object_identity.create_user(
        {"user_id": "1", "identity_source": "http_verify"}, base_dir=_data(box)
    )
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] == "1"
    assert _collisions(box) == []


def test_a_link_to_another_source_or_an_unlink_refuses(box, stub, fresh_ops_throttle):
    object_identity.create_user({"user_id": "1", "identity_source": "other_idp"}, base_dir=_data(box))
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None
    object_identity.set_user_identity_source("1", "http_verify", base_dir=_data(box))
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] == "1"
    object_identity.set_user_identity_source("1", None, base_dir=_data(box))
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None


def test_duplicate_rows_that_disagree_are_not_linked(box, stub):
    data = _data(box)
    object_identity.create_user({"user_id": "1", "identity_source": "http_verify"}, base_dir=data)
    path = object_identity.users_path(data)
    lines = path.read_text().splitlines()
    lines.append(lines[1].rsplit("\t", 1)[0] + "\t")  # same user, no link
    path.write_text("\n".join(lines) + "\n")
    assert object_identity.user_record("1", base_dir=data).identity_source is None
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None


def test_a_remote_user_cannot_stamp_records_as_an_unlinked_local_user(box, stub):
    object_identity.create_user({"user_id": "1"}, base_dir=_data(box))
    assert object_server._signed_in_user_id({"authorization": "Token tok-user-1"}) is None


def test_credentials_left_under_an_id_with_no_user_give_a_remote_identity_nothing(
    box, stub, monkeypatch, fresh_ops_throttle
):
    """A password, a session and an API key left under user id 1, which has no
    users.tsv row, do not make 1 a local user (no collision), and the remote
    identity 1 cannot reach any of them: keys and passwords are managed only
    with a local session of that user or the admin gate, password sign-in needs
    a user row, and a session or key works only for whoever holds its token."""
    import object_api_keys
    import object_credentials

    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    data = _data(box)
    object_credentials.set_password("1", "the old owner's pass", base_dir=data)
    left_session = object_identity.create_session({"user_id": "1"}, base_dir=data)["token"]
    _meta, left_key = object_api_keys.create_api_key("1", "left behind", base_dir=data)
    assert object_identity.user_record("1", base_dir=data) is None

    remote = tok("tok-user-1")
    assert request("/identity", headers=remote)[2]["subject"]["user_id"] == "1"
    assert _collisions(box) == []
    assert object_server._current_identity_session({"authorization": "Token tok-user-1"}) is None

    for method, path, body in (
        ("GET", "/identity/users/1/api-keys", b""),
        ("POST", "/identity/users/1/api-keys", b'{"name": "mine now"}'),
        ("DELETE", "/identity/users/1/api-keys/" + _meta["key_id"], b""),
        ("POST", "/identity/users/1/password", b'{"password": "a brand new password"}'),
        ("DELETE", "/identity/users/1/password", b""),
        ("GET", "/identity/sessions", b""),
    ):
        status, _, payload = request(path, method=method, body=body, headers=remote)
        assert status in (401, 403), (method, path, status, payload)
        assert "token" not in payload and "keys" not in payload and "sessions" not in payload

    # the leftover password signs in nobody, even when it is right
    status, _, payload = request("/identity/session", method="POST", headers=remote,
                                 body=json.dumps({"user_id": "1", "password": "the old owner's pass"}).encode())
    assert status == 401, payload

    # all three are as they were
    assert object_credentials.verify_password("1", "the old owner's pass", base_dir=data)
    assert [k["key_id"] for k in object_api_keys.list_api_keys("1", base_dir=data)] == [_meta["key_id"]]
    assert object_api_keys.resolve_api_key(left_key, base_dir=data) == "1"
    assert object_identity.resolve_session_token(left_session, base_dir=data) is not None


def test_users_file_without_the_column_reads_as_unlinked(tmp_path):
    path = object_identity.users_path(tmp_path)
    path.parent.mkdir(parents=True)
    header = [f for f in object_identity.USER_FIELDS if f != "identity_source"]
    path.write_text(
        "\t".join(header) + "\n"
        + "\t".join(["7", "", "", "", "active", "[]", "[]",
                     "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"]) + "\n"
    )
    record = object_identity.user_record("7", base_dir=tmp_path)
    assert record.active and record.identity_source is None
    assert object_identity.get_user("7", base_dir=tmp_path)["identity_source"] is None


def test_cli_links_and_unlinks(tmp_path, capsys):
    base = ["--data-dir", str(tmp_path)]
    assert object_identity_cli.main(base + ["create-user", "--user-id", "7",
                                            "--identity-source", "http_verify"]) == 0
    assert object_identity.user_record("7", base_dir=tmp_path).identity_source == "http_verify"
    assert object_identity_cli.main(base + ["set-identity-source", "--user-id", "7", "--unlink"]) == 0
    assert object_identity.user_record("7", base_dir=tmp_path).identity_source is None
    assert object_identity_cli.main(base + ["set-identity-source", "--user-id", "7",
                                            "--source", "http_verify"]) == 0
    assert "linked to identity source http_verify" in capsys.readouterr().out
    assert object_identity_cli.main(base + ["set-identity-source", "--user-id", "7",
                                            "--source", "../x"]) == 1


# --- which roles an upstream may confer ---------------------------------------


def _roles_dropped(box):
    return object_ops_log.read_events(
        base_dir=_data(box), kind=object_ops_log.AUTH, event="identity_source_roles_dropped"
    )


def test_by_default_an_upstream_confers_no_roles_and_the_drop_is_recorded(
    box, monkeypatch, fresh_ops_throttle
):
    monkeypatch.setitem(TOKENS, "tok-roles", {"user_id": 4, "roles": ["staff", "viewer", "bad role!"]})
    _, _, payload = request("/identity", headers=tok("tok-roles"))
    assert payload["subject"]["user_id"] == "4"
    assert payload["subject"]["roles"] == []
    request("/identity", headers=tok("tok-roles"))
    [event] = _roles_dropped(box)  # once, not per request
    assert event["user_id"] == "4" and event["label"] == "roles=staff,viewer"
    assert "tok-roles" not in json.dumps(event)


def test_only_allowlisted_roles_are_conferred(box, monkeypatch, fresh_ops_throttle):
    monkeypatch.setenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, " viewer , editor ")
    monkeypatch.setitem(TOKENS, "tok-roles", {"user_id": 4, "roles": ["staff", "viewer", "admin"]})
    _, _, payload = request("/identity", headers=tok("tok-roles"))
    assert payload["subject"]["roles"] == ["viewer"]
    [event] = _roles_dropped(box)
    assert event["label"] == "roles=admin,staff"


def test_no_drop_no_ops_row(box, monkeypatch):
    monkeypatch.setenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, "viewer")
    monkeypatch.setitem(TOKENS, "tok-roles", {"user_id": 4, "roles": ["viewer"]})
    assert request("/identity", headers=tok("tok-roles"))[2]["subject"]["roles"] == ["viewer"]
    assert _roles_dropped(box) == []


def test_a_malformed_allowlist_refuses_the_source(monkeypatch, stub):
    monkeypatch.setenv(object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV, "viewer,not a role")
    sources, error = _env_source(monkeypatch, stub.url)
    assert sources == () and object_identity_sources.IDENTITY_ALLOWED_ROLES_ENV in error


def test_a_source_without_an_allowlist_confers_nothing():
    class Bare:
        name = "bare"

        def resolve(self, headers):
            return object_identity_sources.Principal(user_id="7", source="bare", roles=("x",))

    principal = object_identity_sources.resolve_principal({}, [Bare()])
    assert principal.roles == () and principal.dropped_roles == ("x",)


# --- the account-active check covers remote users ------------------------------


def test_a_remote_user_naming_a_disabled_account_is_refused(box, monkeypatch):
    data = _data(box)
    object_identity.create_account({"account_id": "acct_x"}, base_dir=data)
    monkeypatch.setitem(TOKENS, "tok-acct", {"user_id": 11, "account_id": "acct_x"})
    assert request("/identity", headers=tok("tok-acct"))[2]["subject"]["user_id"] == "11"
    object_identity.set_account_status("acct_x", object_identity.DISABLED_STATUS, base_dir=data)
    assert request("/identity", headers=tok("tok-acct"))[2]["subject"]["user_id"] is None
    assert request("/objects", query_string="format=json", headers=tok("tok-acct"))[0] == 401


def test_a_linked_remote_user_whose_local_account_is_disabled_is_refused(box):
    data = _data(box)
    object_identity.create_account({"account_id": "acct_y"}, base_dir=data)
    object_identity.create_user(
        {"user_id": "1", "account_id": "acct_y", "identity_source": "http_verify"}, base_dir=data
    )
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] == "1"
    object_identity.set_account_status("acct_y", object_identity.DISABLED_STATUS, base_dir=data)
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None


def test_a_linked_remote_user_disabled_here_is_refused(box):
    data = _data(box)
    object_identity.create_user({"user_id": "1", "identity_source": "http_verify"}, base_dir=data)
    object_identity.set_user_status("1", object_identity.DISABLED_STATUS, base_dir=data)
    assert request("/identity", headers=tok("tok-user-1"))[2]["subject"]["user_id"] is None


# --- the cache lifetime ceiling ---------------------------------------------------


@pytest.mark.parametrize("raw, expected", [("60", 60.0), ("61", 60.0), ("3600", 60.0),
                                           ("1e9", 60.0), ("inf", 60.0), ("45", 45.0),
                                           ("0", 0.0), ("-5", 30.0), ("nan", 30.0)])
def test_a_configured_cache_lifetime_is_clamped_to_60(monkeypatch, stub, raw, expected):
    monkeypatch.setenv(object_identity_sources.POSITIVE_CACHE_ENV, raw)
    [source], _ = _env_source(monkeypatch, stub.url)
    assert source.positive_ttl == expected


def test_a_clamped_lifetime_warns_at_startup(monkeypatch, stub, capsys):
    monkeypatch.setenv(object_identity_sources.POSITIVE_CACHE_ENV, "3600")
    _env_source(monkeypatch, stub.url)
    object_server._note_identity_sources()
    err = capsys.readouterr().err
    assert "WARNING" in err and object_identity_sources.POSITIVE_CACHE_ENV in err and "60 s" in err
    monkeypatch.setenv(object_identity_sources.POSITIVE_CACHE_ENV, "60")
    _env_source(monkeypatch, stub.url)
    object_server._note_identity_sources()
    assert "WARNING" not in capsys.readouterr().err


def test_no_cached_answer_outlives_60_seconds(stub, monkeypatch):
    """Not a constructor argument, not a later attribute change, not the upstream's say-so."""
    monkeypatch.setitem(TOKENS, "tok-long", {"user_id": 8, "cache_ttl": 86400, "expires_in": 86400,
                                              "max_age": 86400})
    now = [1000.0]
    source = object_identity_sources.HttpVerifySource(
        url=stub.url, audience=AUDIENCE, positive_ttl=3600, negative_ttl=3600,
        clock=lambda: now[0],
    )
    assert source.positive_ttl == 60.0 and source.negative_ttl == 60.0
    source.positive_ttl = 10_000  # changed after construction
    headers = {"authorization": "Token tok-long"}
    assert source.resolve(headers).user_id == "8"
    now[0] += 59
    source.resolve(headers)
    assert stub.calls == 1
    now[0] += 2
    source.resolve(headers)
    assert stub.calls == 2


# --- a slow upstream cannot hold the verify slots -----------------------------------


class _Drip:
    """A raw TCP upstream that answers one byte at a time, each well inside a
    per-read timeout, so only a deadline for the whole exchange stops it."""

    def __init__(self, phase):
        import socket as _socket

        self.phase = phase
        self.listener = _socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}/v"
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        self.listener.settimeout(0.2)
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            threading.Thread(target=self._drip, args=(conn,), daemon=True).start()

    def _drip(self, conn):
        body = json.dumps({"audience": AUDIENCE, "user_id": 1, "pad": "x" * 200}).encode()
        head = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
        try:
            conn.recv(65536)
            if self.phase == "body":
                conn.sendall(head)
                data = body
            else:
                data = head + body
            for i in range(len(data)):
                if self.stop.is_set():
                    break
                conn.sendall(data[i:i + 1])
                time.sleep(0.05)
        except OSError:
            pass
        finally:
            conn.close()

    def close(self):
        self.stop.set()
        self.listener.close()
        self.thread.join(timeout=5)


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_a_dripping_upstream_is_cut_off_at_the_deadline(phase):
    drip = _Drip(phase)
    try:
        source = object_identity_sources.HttpVerifySource(url=drip.url, audience=AUDIENCE, timeout=0.5)
        started = time.monotonic()
        with pytest.raises(object_identity_sources.IdentityUnavailable):
            source.resolve({"authorization": "Token tok-user-1"})
        assert time.monotonic() - started < 3.0
        # The slot came back: all 8 are free again.
        assert source._inflight._value == object_identity_sources.MAX_CONCURRENT_VERIFICATIONS
        assert source._cache == {}
    finally:
        drip.close()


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
