"""Per-name device tokens (ddt_): the store, the auth path and the admin routes.

A device token lets one device update one DNS name. It authenticates as
nobody (anonymous rights) and carries one server-vouched fact, the name, as
request["_identity"]["device"]["name"]. It is never a session, never sent to
an identity source, and a bad one is a 401 before any object runs.
"""

import base64
import json
import stat
import time
from datetime import datetime, timedelta, timezone

import pytest

import object_device_tokens
import object_identity
import object_identity_sources
import object_ops_log
import object_permission_store
import object_server
from test_object_server import (
    TEST_ADMIN_TOKEN,
    auth_headers,
    create_identity_session,
    enable_admin_token,
    request,
    write_source,
)

PROBE = (
    "import os\n"
    "def _mark():\n"
    "    with open(os.environ['DDT_TEST_PROBE_MARK'], 'a') as handle:\n"
    "        handle.write('x')\n"
    "def GET(request):\n"
    "    _mark()\n"
    "    return {'identity': request.get('_identity'), 'ip': request.get('_client_ip')}\n"
    "def POST(request):\n"
    "    _mark()\n"
    "    return {'identity': request.get('_identity')}\n"
)


@pytest.fixture
def box(tmp_path, monkeypatch):
    root = tmp_path / "objects"
    write_source(root / "probe" / "dyn.py", PROBE)
    data_dir = tmp_path / "data"
    mark = tmp_path / "probe-ran"
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv(object_server.TRUSTED_IN_PROCESS_OBJECTS_ENV, "probe_dyn")
    monkeypatch.setenv("DDT_TEST_PROBE_MARK", str(mark))
    enable_admin_token(monkeypatch)
    object_server._DEVICE_TOKEN_RATE_LOGGED.clear()
    return data_dir


def runs(tmp_path):
    mark = tmp_path / "probe-ran"
    return len(mark.read_text()) if mark.exists() else 0


def bearer(token):
    return [("authorization", f"Bearer {token}")]


def basic(token, user="anything"):
    raw = base64.b64encode(f"{user}:{token}".encode()).decode()
    return [("authorization", f"Basic {raw}")]


def issue(name, headers=None):
    status, _, payload = request(
        "/admin/device-tokens", method="POST",
        body=json.dumps({"name": name}).encode(),
        headers=(headers if headers is not None else auth_headers()) + [("content-type", "application/json")],
    )
    return status, payload


def issued_token(name):
    status, payload = issue(name)
    assert status == 201, payload
    return payload["token"]


def probe(headers, method="GET", body=b"", client=None):
    return request("/objects/probe_dyn", method=method, body=body, headers=headers, client=client)


# ---- the store -------------------------------------------------------------

def test_token_shape_and_only_the_hash_is_stored(tmp_path):
    row, token, revoked = object_device_tokens.issue_token("den.example.net", "u1", base_dir=tmp_path)
    assert revoked is None
    assert token.startswith("ddt_") and len(token) == 36
    assert set(token[4:]) <= set("abcdefghijklmnopqrstuvwxyz234567")
    on_disk = object_device_tokens.device_tokens_path(tmp_path).read_text()
    assert token not in on_disk
    assert object_identity.hash_token(token) in on_disk
    assert "token" not in row.public() and "token_hash" not in row.public()
    mode = stat.S_IMODE(object_device_tokens.device_tokens_path(tmp_path).stat().st_mode)
    assert mode == 0o600


def test_rotation_revokes_at_once_and_keeps_a_tombstone_with_seq(tmp_path):
    first, old, _ = object_device_tokens.issue_token("den.example.net", "u1", base_dir=tmp_path)
    second, new, revoked = object_device_tokens.issue_token("den.example.net", "u1", base_dir=tmp_path)
    assert revoked is not None and revoked.token_hash == first.token_hash
    assert object_device_tokens.check_token(old, base_dir=tmp_path).reason == "revoked"
    assert object_device_tokens.check_token(new, base_dir=tmp_path).name == "den.example.net"
    rows = object_device_tokens.read_rows(base_dir=tmp_path)
    assert len(rows) == 2  # the revoked row is kept
    assert [r.seq for r in rows] == sorted({r.seq for r in rows})
    assert sum(1 for r in rows if r.active) == 1
    assert rows[-1].seq > first.seq and second.seq > revoked.seq
    # revoke keeps it as well, and bumps seq again
    before = max(r.seq for r in rows)
    gone = object_device_tokens.revoke_token("den.example.net", base_dir=tmp_path)
    assert gone is not None and gone.seq == before + 1
    assert len(object_device_tokens.read_rows(base_dir=tmp_path)) == 2
    assert object_device_tokens.list_tokens(base_dir=tmp_path) == []


@pytest.mark.parametrize("given, expected", [
    ("Den.Example.NET.", "den.example.net"),
    ("  den.example.net  ", "den.example.net"),
    ("xn--bcher-kva.example", "xn--bcher-kva.example"),
    ("XN--Bcher-KVA.Example.", "xn--bcher-kva.example"),
    ("xn--strae-oqa.de", "xn--strae-oqa.de"),
    ("a-1.b2.example", "a-1.b2.example"),
])
def test_names_are_normalised(given, expected):
    assert object_device_tokens.normalize_name(given) == expected


@pytest.mark.parametrize("bad", [
    "", "   ", None, 5, "localhost", "-den.example.net", "den-.example.net", "den..example.net",
    "den_x.example.net", "a" * 64 + ".example", ".".join(["a" * 60] * 5), "den example.net",
    "den.example.net..",
    # not ASCII: the A-label is required (IDNA 2003 would turn this into strasse.de)
    "stra\u00dfe.de", "b\u00fccher.example", "den\u200d.example.net", "den\u00ad.example.net",
    # xn-- labels that are not valid punycode, do not round-trip, or decode to ASCII
    "xn--abc-.example", "xn--zz-.example", "xn--abc.example", "xn--a.example",
])
def test_bad_names_are_refused(bad):
    with pytest.raises(object_device_tokens.InvalidDeviceTokenError):
        object_device_tokens.normalize_name(bad)


def test_last_used_is_written_at_most_once_an_hour(tmp_path):
    row, token, _ = object_device_tokens.issue_token("den.example.net", None, base_dir=tmp_path)
    t0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def current():
        (only,) = object_device_tokens.read_rows(base_dir=tmp_path)
        return only

    object_device_tokens.check_token(token, base_dir=tmp_path, now=t0)
    first = current()
    assert first.last_used_at == "2026-01-01T12:00:00Z" and first.seq == row.seq + 1

    object_device_tokens.check_token(token, base_dir=tmp_path, now=t0 + timedelta(minutes=59))
    assert current() == first  # not written again within the hour

    object_device_tokens.check_token(token, base_dir=tmp_path, now=t0 + timedelta(minutes=61))
    later = current()
    assert later.last_used_at == "2026-01-01T13:01:00Z" and later.seq == first.seq + 1


def test_unknown_malformed_and_revoked_are_told_apart_for_the_log_only(tmp_path):
    _row, token, _ = object_device_tokens.issue_token("den.example.net", None, base_dir=tmp_path)
    check = object_device_tokens.check_token
    assert check("ddt_" + "a" * 32, base_dir=tmp_path).reason == "unknown"
    assert check("ddt_short", base_dir=tmp_path).reason == "malformed"
    assert check(token.upper(), base_dir=tmp_path).reason == "malformed"
    assert check(None, base_dir=tmp_path).reason == "malformed"
    object_device_tokens.revoke_token("den.example.net", base_dir=tmp_path)
    result = check(token, base_dir=tmp_path)
    assert result.reason == "revoked" and result.name is None and len(result.hash_prefix) == 8


# ---- the auth path -----------------------------------------------------------

def test_a_valid_bearer_token_reaches_the_object_with_the_device_name(box, tmp_path):
    token = issued_token("Den.Example.NET.")
    status, _, payload = probe(bearer(token))
    assert status == 200, payload
    assert payload["identity"] == {
        "user_id": None, "account_id": None, "roles": [], "subscriptions": [],
        "auth_method": "device_token", "device": {"name": "den.example.net"},
    }
    status, _, payload = request("/identity", headers=bearer(token))
    assert status == 200 and payload["auth"]["method"] == "device_token"
    assert payload["subject"]["user_id"] is None


def test_a_valid_basic_password_works_the_same_and_the_user_name_is_ignored(box, tmp_path):
    token = issued_token("xn--bcher-kva.example")
    for user in ("den", "", "someone else"):
        status, _, payload = probe(basic(token, user=user))
        assert status == 200, payload
        assert payload["identity"]["device"] == {"name": "xn--bcher-kva.example"}
        assert payload["identity"]["auth_method"] == "device_token"


@pytest.mark.parametrize("kind", ["revoked", "unknown", "malformed", "uppercase", "spaced"])
@pytest.mark.parametrize("scheme", ["bearer", "basic"])
def test_a_bad_token_is_401_and_the_object_never_runs(box, tmp_path, kind, scheme):
    token = issued_token("den.example.net")
    if kind == "revoked":
        status, _, _ = request("/admin/device-tokens/den.example.net", method="DELETE", headers=auth_headers())
        assert status == 200
        bad = token
    elif kind == "unknown":
        bad = "ddt_" + "q" * 32
    elif kind == "malformed":
        bad = "ddt_not-a-token"
    elif kind == "uppercase":
        bad = token.upper()
    else:
        bad = " " + token
    headers = bearer(bad) if scheme == "bearer" else basic(bad)
    for method, body in (("GET", b""), ("POST", b"{}")):
        status, response_headers, payload = probe(headers, method=method, body=body)
        assert status == 401, payload
        assert payload["code"] == "device_token_invalid"
        assert payload["error"] == "Device token not accepted."
        assert b"www-authenticate" in response_headers
    # Every route answers the same way, not just objects.
    for path in ("/identity", "/collections", "/health", "/objects"):
        status, _, _ = request(path, headers=headers)
        assert status == 401, path
    assert runs(tmp_path) == 0


def test_a_good_token_runs_the_object(box, tmp_path):
    token = issued_token("den.example.net")
    assert probe(bearer(token))[0] == 200
    assert runs(tmp_path) == 1


def test_rotation_kills_the_old_token(box, tmp_path):
    old = issued_token("den.example.net")
    status, payload = issue("den.example.net")
    assert status == 201 and payload["rotated"] is True
    new = payload["token"]
    assert probe(bearer(old))[0] == 401
    assert probe(bearer(new))[0] == 200
    assert runs(tmp_path) == 1


def test_an_oversize_label_is_400_naming_the_label_its_length_and_the_rule(box, tmp_path):
    """Found by a simulation: the 400 for a 70-character label said only
    "name is not a valid domain name": not which label, not what length."""
    status, payload = issue("b" * 70 + ".example.test")
    assert status == 400
    assert "label that is too long" in payload["error"] and "is 70 characters" in payload["error"]
    assert "1 to 63 characters" in payload["error"] and "'bbbb" in payload["error"]
    assert "b" * 30 not in payload["error"]  # the label is shown cut short


@pytest.mark.parametrize("bad, said", [
    ("den..example.net", "an empty label"),
    ("-den.example.net", "not valid: '-den'"),
    ("den_x.example.net", "not valid: 'den_x'"),
])
def test_a_refused_label_is_named_with_the_rule(bad, said):
    with pytest.raises(object_device_tokens.InvalidDeviceTokenError) as caught:
        object_device_tokens.normalize_name(bad)
    assert said in str(caught.value) and "does not start or end with a hyphen" in str(caught.value)


def test_a_unicode_name_is_400_asking_for_the_a_label(box, tmp_path):
    status, payload = issue("stra\u00dfe.de")
    assert status == 400 and "xn--" in payload["error"]


def test_names_issued_and_checked_the_same_way(box, tmp_path):
    token = issued_token("DEN.example.net.")
    assert probe(bearer(token))[2]["identity"]["device"]["name"] == "den.example.net"
    status, _, payload = request("/admin/device-tokens/Den.Example.NET.", method="DELETE", headers=auth_headers())
    assert status == 200 and payload["name"] == "den.example.net"
    assert probe(bearer(token))[0] == 401


class RecordingSource:
    """An identity source that vouches for everyone and remembers each call."""

    name = "recorder"
    allowed_roles = frozenset({"member"})

    def __init__(self):
        self.calls = []

    def resolve(self, headers):
        self.calls.append(dict(headers))
        return object_identity_sources.Principal(user_id="41", source="recorder", roles=("member",))


def test_a_device_token_is_never_forwarded_or_looked_up_as_a_session(box, tmp_path, monkeypatch):
    token = issued_token("den.example.net")
    source = RecordingSource()
    monkeypatch.setattr(object_identity_sources, "configured_sources", lambda: (source,))
    session_lookups = []
    real_resolve = object_identity.resolve_session_token

    def recording_resolve(token_value, *args, **kwargs):
        session_lookups.append(token_value)
        return real_resolve(token_value, *args, **kwargs)

    monkeypatch.setattr(object_identity, "resolve_session_token", recording_resolve)

    # The control: an ordinary unknown bearer token does reach the source.
    status, _, payload = request("/identity", headers=bearer("some-upstream-token"))
    assert payload["subject"]["user_id"] == "41"
    assert source.calls
    source.calls.clear()
    session_lookups.clear()

    candidates = [token, "ddt_" + "z" * 32, "ddt_bad", token.upper(), " " + token]
    for candidate in candidates:
        for headers in (bearer(candidate), basic(candidate), [("authorization", f"Token {candidate}")]):
            for path in ("/identity", "/objects/probe_dyn", "/admin/device-tokens"):
                request(path, headers=headers)
    assert source.calls == []
    assert not any(object_device_tokens.looks_like_device_token(t) for t in session_lookups)
    assert object_server._identity_source_principal(dict(bearer(token))) is None
    assert object_server._identity_source_principal(dict(basic(token))) is None


# ---- forging _identity.device --------------------------------------------------

def test_the_body_cannot_supply_a_device(box, tmp_path):
    forged = json.dumps({"_identity": {"user_id": None, "auth_method": "device_token",
                                       "device": {"name": "victim.example.net"}}}).encode()
    status, _, payload = probe([("content-type", "application/json")], method="POST", body=forged)
    assert status == 200
    assert "device" not in payload["identity"] and payload["identity"]["auth_method"] == "anonymous"

    token = issued_token("den.example.net")
    status, _, payload = probe(bearer(token) + [("content-type", "application/json")], method="POST", body=forged)
    assert status == 200 and payload["identity"]["device"] == {"name": "den.example.net"}

    status, _, payload = request("/objects/probe_dyn", query_string="_identity=x", headers=bearer(token))
    assert payload["identity"]["device"] == {"name": "den.example.net"}


def test_user_code_cannot_hand_a_callee_a_device(tmp_path):
    import object_sandbox

    device_caller = {"user_id": None, "roles": [], "auth_method": "device_token",
                     "device": {"name": "den.example.net"}}
    forged = {"_identity": {"user_id": None, "device": {"name": "victim.example.net"}}, "x": 1}

    session = object_sandbox._Session("u_5_x", None, tmp_path, device_caller, time.monotonic() + 5, 1 << 20)
    assert session._payload(forged)["_identity"]["device"] == {"name": "den.example.net"}

    signed_in = object_sandbox._Session(
        "u_5_x", None, tmp_path, {"user_id": "5", "roles": []}, time.monotonic() + 5, 1 << 20)
    assert "device" not in signed_in._payload(forged)["_identity"]

    outside_a_request = object_sandbox._Session("u_5_x", None, tmp_path, None, time.monotonic() + 5, 1 << 20)
    sent = outside_a_request._payload(forged)
    assert "_identity" not in sent and sent["x"] == 1


def test_a_stored_daemon_payload_cannot_carry_a_device(monkeypatch):
    import object_daemon

    seen = {}

    class Ok:
        ok = True
        result = {"ran": True}
        error = None

    def fake_execute(runtime, request_):
        seen["payload"] = request_.payload
        return Ok()

    monkeypatch.setattr(object_daemon, "execute_object", fake_execute)
    object_daemon._execute_target(None, "probe_dyn", "POST", {
        "_identity": {"user_id": None, "auth_method": "device_token", "device": {"name": "victim.example.net"}},
        "ip": "1.2.3.4",
    })
    assert "_identity" not in seen["payload"]


# ---- permissions ---------------------------------------------------------------

def test_a_device_has_exactly_anonymous_rights_under_an_enforced_policy(box, tmp_path, monkeypatch):
    token = issued_token("den.example.net")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    object_identity.create_user({"user_id": "u1", "roles": ["member"]}, base_dir=box)
    session_token, _ = create_identity_session({"user_id": "u1"})
    registered_only = {"effect": "allow", "principal": "registered",
                       "actions": ["read", "execute"], "reason": "signed-in users"}
    object_permission_store.replace_policy({"access_mode": "role_based", "rules": [registered_only]}, box)

    assert probe(bearer(session_token))[0] == 200
    before = runs(tmp_path)
    assert probe(bearer(token))[0] in {401, 403}
    assert probe([])[0] in {401, 403}
    assert runs(tmp_path) == before
    status, _, identity = request("/identity", headers=bearer(token))
    assert identity["subject"]["user_id"] is None and identity["subject"]["roles"] == []

    public = {"effect": "allow", "principal": "public", "actions": ["execute", "read"],
              "object_id": "probe_dyn", "reason": "the update endpoint is public"}
    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [registered_only, public]}, box)
    status, _, payload = probe(bearer(token))
    assert status == 200, payload
    assert payload["identity"]["device"] == {"name": "den.example.net"}


def test_store_unreadable_is_503_never_anonymous(box, tmp_path):
    token = issued_token("den.example.net")
    path = object_device_tokens.device_tokens_path(box)
    path.unlink()
    path.mkdir()  # reading it now raises IsADirectoryError
    status, _, payload = probe(bearer(token))
    assert status == 503, payload
    assert runs(tmp_path) == 0


# ---- rate limit and logging ------------------------------------------------------

def test_failures_are_rate_limited_per_address_with_429(box, tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKEN_FAILURE_LIMIT_ENV, "3")
    token = issued_token("den.example.net")
    attacker = ("203.0.113.50", 4000)
    for _ in range(3):
        assert probe(bearer("ddt_" + "x" * 32), client=attacker)[0] == 401
    status, headers, payload = probe(bearer("ddt_" + "y" * 32), client=attacker)
    assert status == 429 and payload["code"] == "device_token_rate_limited"
    assert int(headers[b"retry-after"]) >= 1
    # A good token from the same address still works (NAT, CGNAT: one
    # attacker must not lock out every device behind it) ...
    assert probe(bearer(token), client=attacker)[0] == 200
    # ... and does not reset the count: failures stay 429.
    assert probe(bearer("ddt_" + "z" * 32), client=attacker)[0] == 429
    # Another address is not affected.
    assert probe(bearer(token), client=("198.51.100.8", 4000))[0] == 200
    # Requests without a device token are not affected either.
    assert probe([], client=attacker)[0] == 200


def test_the_rate_limiter_fails_closed_for_failures(box, tmp_path):
    token = issued_token("den.example.net")
    (box / "ratelimit").parent.mkdir(parents=True, exist_ok=True)
    (box / "ratelimit").write_text("not a directory")
    status, _, payload = probe(bearer("ddt_" + "u" * 32))
    assert status == 429, payload
    assert runs(tmp_path) == 0
    assert probe(bearer(token))[0] == 200


def test_failures_are_logged_without_the_token(box, tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.setenv(object_server.DEVICE_TOKEN_FAILURE_LIMIT_ENV, "3")
    good = issued_token("den.example.net")
    unknown = "ddt_" + "m" * 32
    rotated_out = good
    status, payload = issue("den.example.net")
    good = payload["token"]
    assert probe(bearer(good))[0] == 200
    statuses = [probe(bearer(bad), client=("203.0.113.9", 1))[0]
                for bad in (unknown, rotated_out, "ddt_garbage", unknown, unknown)]
    assert statuses == [401, 401, 401, 429, 429]
    request("/admin/device-tokens/den.example.net", method="DELETE", headers=auth_headers())
    probe(bearer(good))

    events = object_ops_log.read_events(base_dir=box, limit=100, kind=object_ops_log.AUTH)
    refused = [e for e in events if e.get("event") == "device_token_refused"]
    limited = [e for e in events if e.get("event") == "device_token_rate_limited"]
    # every 401 is a row; a client held at 429 is one row a minute
    assert len(refused) == 4 and len(limited) == 1
    reasons = sorted(e["label"].split()[0] for e in refused)
    assert reasons == ["reason=malformed", "reason=revoked", "reason=revoked", "reason=unknown"]
    assert all(e["label"].split()[1].startswith("hash=") and len(e["label"].split()[1]) == 13 for e in refused)
    assert {e["identifier"] for e in refused + limited} == {"203.0.113.9", "127.0.0.1"}
    issued = [e for e in events if e.get("event") == "device_token_issued"]
    revoked = [e for e in events if e.get("event") == "device_token_revoked"]
    assert len(issued) == 2 and len(revoked) == 1
    assert issued[0]["identifier"] == "den.example.net" and issued[0]["user_id"] == "admin_token"
    assert "revoked=" in issued[0]["label"]  # the rotation names the old hash prefix

    secrets_ = [good, rotated_out, unknown, "ddt_garbage"]
    full_hashes = [object_identity.hash_token(t).partition(":")[2] for t in secrets_]
    store = object_device_tokens.device_tokens_path(box).resolve()
    for path in box.rglob("*"):
        if not path.is_file() or path.resolve() == store:
            continue
        text = path.read_text(errors="replace")
        for secret in secrets_ + full_hashes:
            assert secret not in text, path
        for full in full_hashes:
            assert full[:9] not in text, path  # at most 8 hex characters of a hash
    captured = capsys.readouterr()
    for secret in secrets_ + full_hashes:
        assert secret not in captured.out and secret not in captured.err
        assert secret not in caplog.text


# ---- the routes -----------------------------------------------------------------

def test_admin_routes_issue_list_and_revoke(box, tmp_path):
    status, payload = issue("den.example.net")
    assert status == 201 and payload["token"].startswith("ddt_") and payload["name"] == "den.example.net"
    status, payload = issue("not a name")
    assert status == 400
    status, _, listed = request("/admin/device-tokens", headers=auth_headers())
    assert status == 200 and [t["name"] for t in listed["device_tokens"]] == ["den.example.net"]
    dumped = json.dumps(listed)
    assert "ddt_" not in dumped and "sha256" not in dumped and "token_hash" not in dumped
    assert request("/admin/device-tokens/den.example.net", method="DELETE", headers=auth_headers())[0] == 200
    assert request("/admin/device-tokens/den.example.net", method="DELETE", headers=auth_headers())[0] == 404
    assert request("/admin/device-tokens", headers=[])[0] == 401
    assert request("/admin/device-tokens", method="PUT", headers=auth_headers())[0] == 405
    assert request("/admin/device-tokens/den.example.net", method="GET", headers=auth_headers())[0] == 405


def test_users_manage_only_names_they_own(box, tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKENS_USER_ISSUE_ENV, "true")
    for user_id in ("alice", "bob"):
        object_identity.create_user({"user_id": user_id}, base_dir=box)
    alice = bearer(create_identity_session({"user_id": "alice"})[0])
    bob = bearer(create_identity_session({"user_id": "bob"})[0])

    status, payload = issue("den.example.net", alice)
    assert status == 201, payload
    alice_token = payload["token"]
    assert issue("den.example.net", alice)[0] == 201  # her own: rotation

    # bob: cannot issue for it, cannot see it, cannot revoke it (404, the same
    # answer as a name nobody issued)
    assert issue("den.example.net", bob)[0] == 403
    assert request("/admin/device-tokens", headers=bob)[2]["device_tokens"] == []
    other = request("/admin/device-tokens/den.example.net", method="DELETE", headers=bob)
    nobody = request("/admin/device-tokens/never.example.net", method="DELETE", headers=bob)
    assert other[0] == nobody[0] == 404 and other[2] == nobody[2]
    assert issue("bob.example.net", bob)[0] == 201
    assert [t["name"] for t in request("/admin/device-tokens", headers=bob)[2]["device_tokens"]] == ["bob.example.net"]
    assert [t["name"] for t in request("/admin/device-tokens", headers=alice)[2]["device_tokens"]] == ["den.example.net"]

    # the admin sees and manages every name, and an admin rotation keeps alice the owner
    listed = request("/admin/device-tokens", headers=auth_headers())[2]["device_tokens"]
    assert {t["name"] for t in listed} == {"den.example.net", "bob.example.net"}
    assert issue("den.example.net")[0] == 201
    assert request("/admin/device-tokens/den.example.net", method="DELETE", headers=alice)[0] == 200
    # revoked, the name is still alice's
    assert issue("den.example.net", bob)[0] == 403
    assert issue("den.example.net", alice)[0] == 201
    # an admin-issued name belongs to no user
    assert issue("admin.example.net")[0] == 201
    assert issue("admin.example.net", alice)[0] == 403
    assert alice_token  # (rotated away above)


def test_by_default_only_the_admin_issues_and_a_user_learns_nothing_about_names(box, tmp_path):
    """Until app-dns owns names, a signed-in user cannot claim a free name, and
    the answer is the same for a free, a taken and a malformed name, so it
    cannot be used to probe which names exist (gremlin 2026-12-05, devtoken
    F1a/F1b). Their existing names can still be listed and revoked."""
    object_identity.create_user({"user_id": "alice"}, base_dir=box)
    alice = bearer(create_identity_session({"user_id": "alice"})[0])
    assert issue("taken.example.net")[0] == 201  # the admin issues
    answers = [issue(name, alice) for name in ("free.example.net", "taken.example.net", "not a name")]
    assert {status for status, _ in answers} == {403}
    assert answers[0][1] == answers[1][1] == answers[2][1]
    assert "operator" in answers[0][1]["error"]
    listed = request("/admin/device-tokens", headers=auth_headers())[2]["device_tokens"]
    assert [t["name"] for t in listed] == ["taken.example.net"]  # nothing was claimed
    assert request("/admin/device-tokens", headers=alice)[0] == 200


def test_a_device_token_can_never_manage_device_tokens(box, tmp_path):
    token = issued_token("den.example.net")
    for headers in (bearer(token), basic(token)):
        assert issue("den.example.net", headers)[0] == 403
        assert issue("other.example.net", headers)[0] == 403
        assert request("/admin/device-tokens", headers=headers)[0] == 403
        assert request("/admin/device-tokens/den.example.net", method="DELETE", headers=headers)[0] == 403
    assert probe(bearer(token))[0] == 200  # still the one live token


def test_an_admin_session_manages_every_name(box, tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKENS_USER_ISSUE_ENV, "true")
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    object_identity.create_user({"user_id": "alice"}, base_dir=box)
    object_identity.create_user({"user_id": "root", "roles": ["admin"]}, base_dir=box)
    alice = bearer(create_identity_session({"user_id": "alice"})[0])
    root = bearer(create_identity_session({"user_id": "root", "roles": ["admin"]})[0])
    assert issue("den.example.net", alice)[0] == 201
    assert [t["name"] for t in request("/admin/device-tokens", headers=root)[2]["device_tokens"]] == ["den.example.net"]
    assert request("/admin/device-tokens/den.example.net", method="DELETE", headers=root)[0] == 200
    events = object_ops_log.read_events(base_dir=box, limit=10, event="device_token_revoked")
    assert events[0]["user_id"] == "root"


# ---- Basic that is not a device token is unchanged ------------------------------

def test_other_basic_credentials_behave_as_before(box, tmp_path):
    for password in ("hunter2", "dbk_notakey", "", "ddx_close"):
        headers = basic(password, user="den")
        assert object_server._authorization_token(dict(headers)) is None
        status, _, payload = probe(headers)
        assert status == 200
        assert payload["identity"]["auth_method"] == "anonymous"
    assert object_server._authorization_token({"authorization": "Basic not-base64!"}) is None
    assert probe([("authorization", "Basic not-base64!")])[0] == 200
    # The admin token as a Basic password is not a credential, as before.
    status, _, payload = request("/identity", headers=basic(TEST_ADMIN_TOKEN))
    assert payload["auth"]["method"] == "anonymous"


def test_the_websocket_refuses_a_device_and_counts_a_bad_one(box, tmp_path, monkeypatch):
    from test_enforcement_fail_closed import _ws_session

    token = issued_token("den.example.net")
    for headers in (bearer(token), bearer("ddt_" + "w" * 32)):
        ws = _ws_session(headers, [])
        assert "websocket.accept" not in ws.kinds()
    events = object_ops_log.read_events(base_dir=box, limit=10, event="device_token_refused")
    assert len(events) == 1 and "reason=unknown" in events[0]["label"]


def test_an_admin_token_that_looks_like_a_device_token_is_never_admin_over_basic(box, monkeypatch):
    admin = "ddt_" + "a" * 32
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", admin)
    assert request("/identity", headers=bearer(admin))[2]["auth"]["method"] == "admin_token"
    status, _, payload = request("/identity", headers=basic(admin))
    assert payload.get("auth", {}).get("method") != "admin_token"
    assert request("/admin/device-tokens", headers=basic(admin))[0] in {401, 403}
    assert request("/admin/device-tokens", headers=bearer(admin))[0] == 200


def _b64(text, *, urlsafe=False, pad=True):
    raw = (base64.urlsafe_b64encode if urlsafe else base64.b64encode)(text.encode()).decode()
    return raw if pad else raw.rstrip("=")


def test_odd_encodings_of_a_device_token_fail_closed(box, tmp_path):
    token = issued_token("den.example.net")
    unpadded = _b64("a:" + token, pad=False)
    assert "=" in _b64("a:" + token)  # the case needs padding
    urlsafe = _b64("~~~:" + token, urlsafe=True)
    assert "-" in urlsafe or "_" in urlsafe
    for authorization in (
        f"Bearer\t{token}",
        f" Bearer {token}",
        f"Token\t{token}",
        f"Basic {unpadded}",
        f"Basic {urlsafe}",
        f"Basic {token}",
        f"Digest username=x, ddt_={token}",
        f"Bearer\tDDT_{'q' * 32}",
    ):
        status, _, payload = probe([("authorization", authorization)])
        assert status == 401, (authorization, payload)
    assert runs(tmp_path) == 0
    # A ddt_ in the middle of some other credential is not a device token.
    status, _, payload = probe(bearer("sessionxddt_" + "q" * 20))
    assert status == 200 and payload["identity"]["auth_method"] == "anonymous"


def test_websocket_failures_count_against_the_callers_address(box, tmp_path):
    import asyncio

    from test_object_realtime import _WS, _settle

    async def connect():
        ws = _WS(bearer("ddt_" + "v" * 32))
        ws.scope["client"] = ("203.0.113.77", 5000)
        task = asyncio.ensure_future(object_server.app(ws.scope, ws.receive, ws.send))
        await ws.to_server.put({"type": "websocket.connect"})
        await _settle()
        await ws.to_server.put({"type": "websocket.disconnect"})
        await asyncio.wait_for(task, timeout=2)
        return ws

    ws = asyncio.run(connect())
    assert "websocket.accept" not in ws.kinds()
    events = object_ops_log.read_events(base_dir=box, limit=10, event="device_token_refused")
    assert [e["identifier"] for e in events] == ["203.0.113.77"]


def test_the_entry_check_is_reused_for_the_rest_of_the_request(box, tmp_path, monkeypatch):
    token = issued_token("den.example.net")
    real_check = object_device_tokens.check_token
    calls = []

    def revoked_after_the_first_look(token_value, **kwargs):
        calls.append(token_value)
        result = real_check(token_value, **kwargs)
        if len(calls) > 1:  # revoked mid-request
            return object_device_tokens.DeviceTokenCheck(None, "revoked", result.hash_prefix)
        return result

    monkeypatch.setattr(object_device_tokens, "check_token", revoked_after_the_first_look)
    status, _, payload = probe(bearer(token))
    assert status == 200, payload
    assert payload["identity"]["device"] == {"name": "den.example.net"}
    assert len(calls) == 1  # one store read for the whole request
    assert object_ops_log.read_events(base_dir=box, limit=10, event="device_token_refused") == []


def test_a_user_may_hold_only_so_many_active_names(box, tmp_path, monkeypatch):
    monkeypatch.setenv(object_server.DEVICE_TOKENS_USER_ISSUE_ENV, "true")
    monkeypatch.setenv(object_server.DEVICE_TOKENS_PER_USER_ENV, "2")
    object_identity.create_user({"user_id": "alice"}, base_dir=box)
    alice = bearer(create_identity_session({"user_id": "alice"})[0])
    assert issue("one.example.net", alice)[0] == 201
    assert issue("two.example.net", alice)[0] == 201
    status, payload = issue("three.example.net", alice)
    assert status == 409 and payload["limit"] == 2 and "Revoke" in payload["error"]
    assert issue("two.example.net", alice)[0] == 201  # rotation is not a new name
    assert request("/admin/device-tokens/one.example.net", method="DELETE", headers=alice)[0] == 200
    assert issue("three.example.net", alice)[0] == 201
    # the admin gate is exempt
    for n in range(3):
        assert issue(f"admin{n}.example.net")[0] == 201


def test_the_store_is_never_written_readable_by_others(tmp_path, monkeypatch):
    import os

    modes = []
    real_replace = os.replace

    def watching_replace(src, dst, *args, **kwargs):
        modes.append(stat.S_IMODE(os.stat(src).st_mode))
        return real_replace(src, dst, *args, **kwargs)

    old_umask = os.umask(0o022)
    try:
        monkeypatch.setattr(os, "chmod", lambda *a, **k: None)  # mode must not depend on it
        monkeypatch.setattr(os, "replace", watching_replace)
        object_device_tokens.issue_token("den.example.net", None, base_dir=tmp_path)
    finally:
        os.umask(old_umask)
    assert modes == [0o600]
    leftovers = [p.name for p in object_device_tokens.device_tokens_path(tmp_path).parent.iterdir()
                 if p.name.endswith(".tmp")]
    assert leftovers == []
