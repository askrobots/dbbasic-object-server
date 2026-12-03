"""A requested enforcement stays enforced when the box drifts after it started.

DBBASIC_ENABLE_PERMISSION_ENFORCEMENT=true used to be a request that a
readiness gate could quietly decline on every request: the gate re-read the
identity store and the policy each time, and whenever one of its checks
failed the request ran in shadow mode -- decided, logged, and served anyway.
A box that started healthy went open the moment its last session expired,
its last user was disabled, its users file became unreadable, its policy
file was corrupted or set to `password` mode. Collection reads returned
every row to anonymous callers and objects with no grant executed.

These tests start a healthy enforced box, break one thing, and check that a
non-admin request still gets only what the policy grants. Each has a
lockout twin: the admin token still gets in, /health still answers, and the
owner can repair the state over HTTP where that is possible at all.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

import object_identity
import object_permission_audit
import object_permission_store
import object_permissions
import object_server
import object_user_files
from test_object_server import raw_request, request, write_records, write_source

TOKEN = "e" * 32
ADMIN = [("authorization", f"Token {TOKEN}")]

POLICY = {
    "access_mode": "role_based",
    "rules": [
        {
            "effect": "allow",
            "principal": "registered",
            "actions": ["read"],
            "collection": "contacts",
            "row_filter": {"owner_id": "$user_id"},
            "reason": "own contacts",
        },
        {
            "effect": "allow",
            "principal": "registered",
            "actions": ["read"],
            "collection": "files",
            "row_filter": {"owner_id": "$user_id"},
            "reason": "own files",
        },
    ],
}


def run_lifespan():
    sent = []
    inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive():
        return inbox.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(object_server._handle_lifespan(receive, send))
    return sent[0]


class Box:
    def __init__(self, data_dir, alice_token, alice_session_id, file_id):
        self.data_dir = data_dir
        self.alice_token = alice_token
        self.alice_session_id = alice_session_id
        self.file_id = file_id

    @property
    def alice(self):
        return [("authorization", f"Bearer {self.alice_token}")]


def _write_schema(data_dir, name, payload):
    path = data_dir / "schemas" / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


@pytest.fixture
def box(tmp_path, monkeypatch):
    """A healthy enforced box whose only non-admin sign-in path is one live session."""
    data_dir = tmp_path / "data"
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    for name in (
        object_server.PERMISSION_AUDIT_ENV,
        object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV,
        object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV,
        object_server.PERMISSION_TRUST_HEADERS_ENV,
        object_server.SESSION_LOGIN_ENV,
        object_server.SESSION_LOGIN_TOKEN_ENV,
        object_server.PASSWORD_LOGIN_ENV,
        object_server.REQUIRE_KNOWN_IDENTITY_USERS_ENV,
        "DBBASIC_IDENTITY_VERIFY_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.USER_FILES_ENABLED_ENV, "true")

    object_permission_store.replace_policy(POLICY, base_dir=data_dir)
    _write_schema(
        data_dir,
        "contacts",
        {
            "fields": [{"name": "id"}, {"name": "name"}, {"name": "owner_id"}],
            "search": {"fields": ["name"]},
        },
    )
    write_records(
        data_dir,
        "contacts",
        "id\tname\towner_id\n1\tAlice note\talice\n2\tBob note\tbob\n",
    )
    write_records(
        data_dir,
        "files",
        "id\tfilename\tcontent_type\tsize\towner_id\nf1\tbob.txt\ttext/plain\t6\tbob\n",
    )
    object_user_files.save_file("bob", "f1", b"bobbin", base_dir=data_dir)
    write_source(
        tmp_path / "objects" / "secret" / "runner.py",
        "def GET(request):\n    return {'ran': True}\n",
    )

    object_identity.create_user({"user_id": "alice", "email": "alice@example.org"}, base_dir=data_dir)
    created = object_identity.create_session({"user_id": "alice"}, base_dir=data_dir)

    assert run_lifespan()["type"] == "lifespan.startup.complete"
    b = Box(data_dir, created["token"], created["session"]["session_id"], "f1")
    # baseline: healthy, enforced, fenced
    assert object_server._permission_enforcement_enabled() is True
    _assert_fenced(b)
    status, _, payload = request("/collections/contacts/records", headers=b.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]
    return b


SECRETS = (b"Alice note", b"Bob note", b"bobbin", b'"ran"')
REFUSED = (401, 403, 503)


def _no_secret(body):
    assert not any(secret in body for secret in SECRETS), body


def _assert_fenced(b, *, check_audit=True):
    """Anonymous gets nothing the policy does not grant, on every surface.

    Asserts on the data (no private row, file byte or object result in any
    body) and on the exact refusal, and that a single-record answer does not
    tell an existing id from a missing one.
    """
    status, _, body = raw_request("/collections/contacts/records")
    _no_secret(body)
    assert status in REFUSED, (status, body)
    existing = raw_request("/collections/contacts/records/2")
    missing = raw_request("/collections/contacts/records/999")
    _no_secret(existing[2])
    assert existing[0] in REFUSED, existing
    assert (existing[0], existing[2]) == (missing[0], missing[2])
    status, _, body = raw_request("/objects/secret_runner")
    _no_secret(body)
    assert status in REFUSED, (status, body)
    existing = raw_request(f"/api/files/{b.file_id}")
    missing = raw_request("/api/files/nosuchfile")
    _no_secret(existing[2])
    assert existing[0] in REFUSED, existing
    assert (existing[0], existing[2]) == (missing[0], missing[2])
    status, _, body = raw_request("/api/search", query_string="q=note")
    _no_secret(body)
    assert status in REFUSED or json.loads(body).get("total_count") == 0, (status, body)
    anonymous = object_permissions.PermissionSubject.anonymous()
    assert object_server._ws_can_subscribe(anonymous, "contacts") is False
    if check_audit:
        entries = object_permission_audit.get_permission_audit(b.data_dir)
        assert entries, "enforced requests are audited"
        last = entries[-1]
        assert last["enforced"] is True
        assert "enforcement_blocked" not in last


def _assert_admin_gets_in(b):
    status, _, payload = request("/health")
    assert status == 200, payload
    status, _, payload = request("/permissions/status", headers=ADMIN)
    assert status == 200, payload
    status, _, payload = request("/objects/secret_runner", headers=ADMIN)
    assert status == 200 and payload == {"ran": True}, (status, payload)




def _expire_every_session(monkeypatch):
    future = object_identity._now() + object_identity.timedelta(days=400)
    monkeypatch.setattr(object_identity, "_now", lambda: future)


# ---- 1. the only session expires -----------------------------------------------------


def test_drift_last_session_expires_stays_enforced(box, monkeypatch):
    _expire_every_session(monkeypatch)
    _assert_fenced(box)


def test_last_session_expired_admin_token_still_works_and_can_mint_a_session(box, monkeypatch):
    _expire_every_session(monkeypatch)
    _assert_admin_gets_in(box)
    status, _, created = request(
        "/identity/sessions",
        method="POST",
        body=json.dumps({"user_id": "alice", "ttl_seconds": 3600 * 24 * 800}).encode(),
        headers=ADMIN,
    )
    assert status == 201, created
    status, _, payload = request(
        "/collections/contacts/records",
        headers=[("authorization", f"Bearer {created['token']}")],
    )
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]


# ---- 2. the only session is revoked --------------------------------------------------


def test_drift_last_session_revoked_stays_enforced(box):
    object_identity.revoke_session(box.alice_session_id, base_dir=box.data_dir)
    _assert_fenced(box)


# ---- 3. session login is the only path and its last user is disabled ------------------


@pytest.fixture
def session_login_box(box, monkeypatch):
    monkeypatch.setenv(object_server.SESSION_LOGIN_ENV, "true")
    monkeypatch.setenv(object_server.SESSION_LOGIN_TOKEN_ENV, "s" * 32)
    object_identity.revoke_session(box.alice_session_id, base_dir=box.data_dir)
    readiness = object_server.object_permission_status.enforcement_readiness(
        base_dir=box.data_dir, permissions=object_server._permission_readiness_inputs()
    )
    assert readiness["can_enable_enforcement"] is True  # session login is the path
    object_identity.set_user_status("alice", "disabled", base_dir=box.data_dir)
    return box


def test_drift_last_user_disabled_with_session_login_stays_enforced(session_login_box):
    _assert_fenced(session_login_box)


def test_last_user_disabled_admin_token_still_works_and_can_re_enable(session_login_box):
    _assert_admin_gets_in(session_login_box)
    object_identity.set_user_status("alice", "active", base_dir=session_login_box.data_dir)
    readiness = object_server.object_permission_status.enforcement_readiness(
        base_dir=session_login_box.data_dir,
        permissions=object_server._permission_readiness_inputs(),
    )
    assert readiness["can_enable_enforcement"] is True


# ---- 4. the identity store becomes unreadable --------------------------------------------


def _break_users_file(data_dir):
    path = object_identity.users_path(data_dir)
    path.rename(path.with_name(path.name + ".saved"))
    path.mkdir()


def _repair_users_file(data_dir):
    """Put the file back as it was. (Re-creating alice with create_user is refused
    while her session is still signed in: it would hand the session on.)"""
    path = object_identity.users_path(data_dir)
    path.rmdir()
    path.with_name(path.name + ".saved").rename(path)


def test_drift_identity_store_unreadable_anonymous_gets_policy(box):
    _break_users_file(box.data_dir)
    _assert_fenced(box)


def test_drift_identity_store_unreadable_signed_in_user_gets_503(box):
    _break_users_file(box.data_dir)
    status, headers, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 503, (status, payload)
    assert payload["code"] == "identity_store_unavailable"
    assert headers[b"retry-after"] == str(object_server.IDENTITY_UNAVAILABLE_RETRY_AFTER_SECONDS).encode()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 000 file")
def test_drift_identity_store_chmod_000_stays_enforced(box):
    path = object_identity.users_path(box.data_dir)
    path.chmod(0)
    try:
        _assert_fenced(box)
    finally:
        path.chmod(0o600)


def test_identity_store_unreadable_admin_token_still_works_and_box_recovers(box):
    _break_users_file(box.data_dir)
    _assert_admin_gets_in(box)
    status, _, payload = request("/permissions/status", headers=ADMIN)
    assert payload["identity"]["valid"] is False and payload["identity"]["error"]
    _repair_users_file(box.data_dir)
    status, _, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]


# ---- 5-7. the policy file becomes invalid or unreadable ----------------------------------


def _corrupt_policy(data_dir, text="{not json"):
    object_permission_store.policy_path(data_dir).write_text(text)


def test_drift_policy_invalid_json_stays_enforced_on_object_routes(box):
    _corrupt_policy(box.data_dir)
    status, _, payload = request("/objects/secret_runner")
    assert status == 503 and payload != {"ran": True}, (status, payload)
    assert payload["code"] == "permission_policy_unavailable"
    assert "JSON" not in payload["error"]  # no parse error for strangers


def test_drift_policy_invalid_json_stays_enforced_on_collection_routes(box):
    _corrupt_policy(box.data_dir)
    _assert_fenced(box, check_audit=False)
    status, _, payload = request("/api/search", query_string="q=note")
    assert status == 503 and payload["code"] == "permission_policy_unavailable", payload
    status, _, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 503 and payload["code"] == "permission_policy_unavailable", payload
    assert "JSON" not in payload["error"]


def test_drift_policy_invalid_access_mode_stays_enforced(box):
    _corrupt_policy(box.data_dir, json.dumps({"access_mode": "bogus", "rules": []}))
    _assert_fenced(box, check_audit=False)
    status, _, payload = request("/objects/secret_runner")
    assert status == 503 and payload["code"] == "permission_policy_unavailable", payload


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 000 file")
def test_drift_policy_unreadable_oserror_answers_503_not_500(box):
    path = object_permission_store.policy_path(box.data_dir)
    path.chmod(0)
    try:
        status, _, payload = request("/objects/secret_runner")
        assert status == 503 and payload["code"] == "permission_policy_unavailable", payload
        status, _, payload = request("/collections/contacts/records")
        assert status == 503, payload
    finally:
        path.chmod(0o600)


def test_invalid_policy_admin_token_still_works_and_repairs_with_put(box):
    _corrupt_policy(box.data_dir)
    _assert_admin_gets_in(box)
    status, _, payload = request("/permissions/status", headers=ADMIN)
    assert payload["policy"]["valid"] is False and "JSON" in payload["policy"]["error"]
    status, _, payload = request(
        "/permissions/policy", method="PUT", body=json.dumps(POLICY).encode(), headers=ADMIN
    )
    assert status == 200, payload
    status, _, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]
    status, _, _ = request("/objects/secret_runner")
    assert status == 403


# ---- 8. the policy is switched to password mode --------------------------------------------


def test_drift_policy_switched_to_password_mode_stays_enforced(box):
    status, _, payload = request(
        "/permissions/policy",
        method="PUT",
        body=json.dumps({**POLICY, "access_mode": "password"}).encode(),
        headers=ADMIN,
    )
    assert status == 200, payload
    _assert_fenced(box)
    status, _, payload = request("/objects/secret_runner")
    assert status == 401, payload


def test_password_mode_admin_token_still_works_and_switches_back(box):
    request(
        "/permissions/policy",
        method="PUT",
        body=json.dumps({**POLICY, "access_mode": "password"}).encode(),
        headers=ADMIN,
    )
    _assert_admin_gets_in(box)
    status, _, _ = request(
        "/permissions/policy", method="PUT", body=json.dumps(POLICY).encode(), headers=ADMIN
    )
    assert status == 200
    status, _, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]


# ---- 9. the admin token is unset ------------------------------------------------------


def test_drift_admin_token_removed_from_env_stays_enforced(box, monkeypatch):
    monkeypatch.delenv(object_server.ADMIN_TOKEN_ENV)
    _assert_fenced(box)
    status, _, payload = request("/permissions/status", headers=ADMIN)
    assert status == 403, payload


def test_drift_admin_token_unset_at_start_with_the_override_starts_enforced(box, monkeypatch):
    monkeypatch.delenv(object_server.ADMIN_TOKEN_ENV)
    monkeypatch.setenv(object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV, "true")
    assert run_lifespan()["type"] == "lifespan.startup.complete"
    _assert_fenced(box)


# ---- 10. the other surfaces, one representative drift --------------------------------------


def test_drift_search_record_detail_files_and_websocket_stay_enforced(box, monkeypatch):
    _expire_every_session(monkeypatch)
    status, _, payload = request("/api/search", query_string="q=note")
    assert status != 200 or payload["total_count"] == 0, payload
    status, _, payload = request("/collections/contacts/records/2")
    assert status != 200, payload
    status, _, body = raw_request(f"/api/files/{box.file_id}")
    assert status != 200 and body != b"bobbin"
    alice = object_permissions.PermissionSubject(user_id="alice")
    assert object_server._ws_can_subscribe(alice, "secret_notes") is False
    assert object_server._ws_can_subscribe(alice, "contacts") is True


# ---- the mode word -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("enforce", "audit", "mode"),
    [(None, None, "off"), (None, "true", "audit"), ("true", None, "enforced"), ("true", "true", "enforced")],
)
def test_status_mode_field_off_audit_enforced(box, monkeypatch, enforce, audit, mode):
    for name, value in ((object_server.PERMISSION_ENFORCEMENT_ENV, enforce),
                        (object_server.PERMISSION_AUDIT_ENV, audit)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    _, _, status = request("/permissions/status", headers=ADMIN)
    assert status["permissions"]["mode"] == mode
    _, _, identity = request("/identity")
    assert identity["permissions"]["mode"] == mode
    _, _, admin = request("/admin/status", headers=ADMIN)
    assert admin["permissions"]["mode"] == mode
    assert admin["capabilities"]["permission_enforcement"]["mode"] == mode
    _, _, health = request("/health", query_string="capacity=true", headers=ADMIN)
    assert health["config"]["permission_mode"] == mode


# ---- readiness is diagnostics: watched, never a switch -------------------------------------


def test_enforcement_does_not_read_the_identity_store_to_decide(box, monkeypatch):
    def boom(**_kwargs):
        raise AssertionError("readiness must not run per request")

    monkeypatch.setattr(object_server.object_permission_status, "enforcement_readiness", boom)
    monkeypatch.setattr(object_server, "_permission_readiness_watch", lambda: None)
    assert object_server._permission_enforcement_enabled() is True
    status, _, _ = request("/collections/contacts/records")
    assert status in (401, 403)
    status, _, payload = request("/collections/contacts/records", headers=box.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]


def test_requests_run_the_readiness_watch(box, monkeypatch):
    calls = []
    monkeypatch.setattr(object_server, "_permission_readiness_watch", lambda: calls.append(1))
    request("/health")
    request("/collections/contacts/records")
    assert len(calls) == 2


def _readiness_rows(data_dir):
    return [
        row for row in object_server.object_ops_log.read_events(base_dir=data_dir)
        if row["kind"] == "permission_readiness"
    ]


def test_readiness_watch_logs_once_per_transition_and_at_most_once_a_minute(box, monkeypatch, caplog, capsys):
    import logging

    t0 = object_server.time.monotonic()
    watch = object_server._permission_readiness_watch
    capsys.readouterr()
    with caplog.at_level(logging.INFO, logger="dbbasic.object_server"):
        watch(now=t0 + 1)
        assert _readiness_rows(box.data_dir) == []  # healthy since startup

        real_now = object_identity._now
        _expire_every_session(monkeypatch)
        watch(now=t0 + 2)  # inside the minute: not even checked
        assert _readiness_rows(box.data_dir) == []

        watch(now=t0 + 70)
        rows = _readiness_rows(box.data_dir)
        assert len(rows) == 1
        assert rows[0]["mode"] == "enforced"
        assert rows[0]["appeared"] == [object_server.object_permission_status.NO_SIGN_IN_PATH_PROBLEM]
        errors = [r for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1 and "Permission enforcement is ON" in errors[0].getMessage()
        assert "[dbbasic] ERROR: Permission enforcement is ON" in capsys.readouterr().err

        watch(now=t0 + 140)  # same problem: no new row, no new error
        assert len(_readiness_rows(box.data_dir)) == 1

        monkeypatch.setattr(object_identity, "_now", real_now)
        watch(now=t0 + 210)
        rows = _readiness_rows(box.data_dir)
        assert len(rows) == 2
        cleared = [row for row in rows if row.get("cleared")]
        assert len(cleared) == 1 and cleared[0]["problems"] == []
        status, _, payload = request(
            "/admin/ops", query_string="kind=permission_readiness", headers=ADMIN
        )
        assert status == 200 and len(payload["events"]) == 2, payload
    assert len([r for r in caplog.records if r.levelname == "ERROR"]) == 1


def test_a_failed_first_watch_is_no_baseline_and_logs_nothing_later(box, monkeypatch, caplog):
    """A worker that skipped the lifespan and whose first check raised kept an empty
    baseline, then reported every existing problem as "appeared" a minute later."""
    import logging

    _expire_every_session(monkeypatch)  # a problem that exists from the start
    object_server._PERMISSION_READINESS_STATE.pop(str(box.data_dir), None)  # no lifespan here
    real = object_server._permission_enforcement_problems
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise OSError("transient")
        return real()

    monkeypatch.setattr(object_server, "_permission_enforcement_problems", flaky)
    t0 = object_server.time.monotonic()
    with caplog.at_level(logging.INFO, logger="dbbasic.object_server"):
        object_server._permission_readiness_watch(now=t0)        # raises inside: no baseline
        object_server._permission_readiness_watch(now=t0 + 70)   # first good check: the baseline
        object_server._permission_readiness_watch(now=t0 + 140)  # unchanged
    assert len(calls) == 3
    assert _readiness_rows(box.data_dir) == []
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_admin_status_alert_names_a_runtime_problem_and_says_enforced(box, monkeypatch):
    _expire_every_session(monkeypatch)
    status, _, payload = request("/admin/status", headers=ADMIN)
    assert status == 200
    alert = payload["alerts"][0]
    assert alert.startswith("Permission enforcement is ON") and "No non-admin sign-in path" in alert
    assert payload["capabilities"]["permission_enforcement"]["blocked"] is False
    assert payload["permissions"]["mode"] == "enforced"


# ---- audit mode serves what "off" serves ----------------------------------------------------


@pytest.mark.parametrize("audit", [None, "true"])
def test_audit_mode_keeps_off_mode_admin_gates(box, monkeypatch, audit):
    """Turning the audit log on must not change what is served. It used to skip the
    admin gate on collection reads, record detail, search and user files."""
    monkeypatch.delenv(object_server.PERMISSION_ENFORCEMENT_ENV)
    if audit:
        monkeypatch.setenv(object_server.PERMISSION_AUDIT_ENV, audit)
    assert object_server._permission_mode() == ("audit" if audit else "off")
    before = len(object_permission_audit.get_permission_audit(box.data_dir))
    for who in ([], box.alice):
        status, _, payload = request("/collections/contacts/records", headers=who)
        assert status == 401, payload
        status, _, payload = request("/collections/contacts/records/2", headers=who)
        assert status == 401, payload
        status, _, payload = request("/collections/contacts/records/missing", headers=who)
        assert status == 401, payload  # no 404 before the gate
        status, _, payload = request("/api/search", query_string="q=note", headers=who)
        assert status == 401, payload
        status, _, body = raw_request(f"/api/files/{box.file_id}", headers=who)
        assert status == 401 and body != b"bobbin"
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and len(payload["records"]) == 2
    status, _, payload = request("/api/search", query_string="q=note", headers=ADMIN)
    assert status == 200 and payload["total_count"] == 2
    after = object_permission_audit.get_permission_audit(box.data_dir)
    if audit:
        # still an observer: the refused requests were decided and logged, never enforced
        assert len(after) > before
        assert all(entry["enforced"] is False for entry in after[before:])
        assert all("enforcement_blocked" not in entry for entry in after[before:])
    else:
        assert len(after) == before


# ---- an unreadable policy, enforced: 503 for non-admins, the admin token still decides ----


@pytest.fixture
def forced_box(box, monkeypatch):
    """The old override set: a no-op now, kept to show it changes nothing."""
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    return box


def test_invalid_policy_when_enforced_answers_503_without_the_parse_error(forced_box):
    _corrupt_policy(forced_box.data_dir)
    for path in ("/objects/secret_runner", "/collections/contacts/records",
                 "/collections/contacts/records/2"):
        status, _, payload = request(path)
        assert status == 503, (path, payload)
        assert payload["code"] == "permission_policy_unavailable"
        assert "JSON" not in json.dumps(payload) and "error_detail" not in payload
    status, _, payload = request("/api/search", query_string="q=note")
    assert status == 503 and payload["code"] == "permission_policy_unavailable"
    status, _, payload = request(
        "/collections/contacts/records",
        method="POST",
        body=json.dumps({"name": "x", "owner_id": "bob"}).encode(),
        headers=forced_box.alice + [("content-type", "application/json")],
    )
    assert status == 503, payload
    status, _, payload = request(
        "/collections/contacts/records/2",
        method="PUT",
        body=json.dumps({"name": "x"}).encode(),
        headers=forced_box.alice + [("content-type", "application/json")],
    )
    assert status == 503, payload


def test_invalid_policy_when_enforced_lets_the_admin_token_read_run_and_repair(forced_box):
    _corrupt_policy(forced_box.data_dir)
    status, _, payload = request("/objects/secret_runner", headers=ADMIN)
    assert status == 200 and payload == {"ran": True}
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and len(payload["records"]) == 2, payload
    entry = object_permission_audit.get_permission_audit(forced_box.data_dir)[-1]
    assert "JSON" in entry["error"] and entry["decision"]["allowed"] is True
    # Search lists every collection name, and a broken policy file keeps a name from
    # quietly becoming known or unknown (object_collections), so the admin token gets
    # the 503 too -- with the detail, and never a crash.
    status, _, payload = request("/api/search", query_string="q=note", headers=ADMIN)
    assert status == 503 and "JSON" in payload["error_detail"], payload
    status, _, payload = request(
        "/permissions/policy", method="PUT", body=json.dumps(POLICY).encode(), headers=ADMIN
    )
    assert status == 200, payload
    status, _, payload = request("/collections/contacts/records", headers=forced_box.alice)
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]


def test_unreadable_identity_store_when_enforced_answers_503_to_a_signed_in_user(forced_box):
    """A customer with a valid session is not silently turned into a stranger."""
    _break_users_file(forced_box.data_dir)
    status, headers, payload = request("/collections/contacts/records", headers=forced_box.alice)
    assert status == 503, payload
    assert payload["code"] == "identity_store_unavailable"
    assert headers[b"retry-after"] == b"2"
    cookie = [("cookie", f"{object_server.SESSION_COOKIE_NAME}={forced_box.alice_token}")]
    status, _, payload = request("/objects/secret_runner", headers=cookie)
    assert status == 503 and payload["code"] == "identity_store_unavailable", payload
    # no credential: anonymous, and the policy decides
    status, _, payload = request("/collections/contacts/records")
    assert status in (401, 403), payload
    # the admin token never touches the store
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and len(payload["records"]) == 2


def _replace_with_directory(path):
    path.rename(path.with_name(path.name + ".bak"))
    path.mkdir()


def _assert_identity_503(headers):
    status, response_headers, payload = request("/collections/contacts/records", headers=headers)
    assert status == 503, payload
    assert payload["code"] == "identity_store_unavailable"
    assert response_headers[b"retry-after"] == b"2"


def test_unreadable_api_keys_file_answers_503_to_a_key_holder(box):
    """resolve_api_key swallowed the OSError, so a key holder became anonymous."""
    import object_api_keys

    _, key = object_api_keys.create_api_key("alice", "laptop", base_dir=box.data_dir)
    status, _, payload = request("/collections/contacts/records", headers=[("authorization", f"Bearer {key}")])
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]
    _replace_with_directory(object_api_keys.api_keys_path(box.data_dir))
    _assert_identity_503([("authorization", f"Bearer {key}")])
    status, _, _ = request("/collections/contacts/records")
    assert status in (401, 403)


def test_unreadable_sessions_file_answers_503_to_a_session_holder(box):
    _replace_with_directory(object_identity.sessions_path(box.data_dir))
    _assert_identity_503(box.alice)
    status, _, _ = request("/collections/contacts/records")
    assert status in (401, 403)
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and len(payload["records"]) == 2


def test_unreadable_users_file_answers_503_to_trusted_identity_headers(box, monkeypatch):
    monkeypatch.setenv(object_server.PERMISSION_TRUST_HEADERS_ENV, "true")
    status, _, payload = request("/collections/contacts/records", headers=[("x-dbbasic-user-id", "alice")])
    assert status == 200 and [r["id"] for r in payload["records"]] == ["1"]
    _break_users_file(box.data_dir)
    _assert_identity_503([("x-dbbasic-user-id", "alice")])


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod 000 file")
def test_unreadable_policy_when_enforced_answers_503_not_500(forced_box):
    path = object_permission_store.policy_path(forced_box.data_dir)
    path.chmod(0)
    try:
        status, _, payload = request("/objects/secret_runner")
        assert status == 503 and payload["code"] == "permission_policy_unavailable", payload
        status, _, payload = request("/collections/contacts/records")
        assert status == 503, payload
        status, _, payload = request("/objects/secret_runner", headers=ADMIN)
        assert status == 200, payload
    finally:
        path.chmod(0o600)


# ---- single-record reads are no oracle for which ids exist --------------------------------


def _drop_contacts_schema(data_dir):
    (data_dir / "schemas" / "contacts.json").unlink()


@pytest.mark.parametrize("schema", [True, False])
def test_record_detail_answers_a_hidden_row_like_a_missing_one(box, schema):
    if not schema:
        _drop_contacts_schema(box.data_dir)
    # anonymous: refused at the collection level, whatever the id
    existing = raw_request("/collections/contacts/records/2")
    missing = raw_request("/collections/contacts/records/999")
    assert existing[0] in (401, 403) and (existing[0], existing[2]) == (missing[0], missing[2])
    # a row-filtered user: someone else's row is "not found", like a missing id
    status, _, payload = request("/collections/contacts/records/2", headers=box.alice)
    assert status == 404 and payload == {"status": "error", "error": "Record not found: contacts/2"}
    status, _, payload = request("/collections/contacts/records/999", headers=box.alice)
    assert status == 404 and payload == {"status": "error", "error": "Record not found: contacts/999"}
    status, _, payload = request("/collections/contacts/records/1", headers=box.alice)
    assert status == 200 and payload["record"]["name"] == "Alice note"


def test_user_file_by_id_answers_someone_elses_file_like_a_missing_one(box):
    status, _, payload = request(f"/api/files/{box.file_id}", headers=box.alice)
    assert status == 404 and payload == {"status": "error", "error": "File not found"}
    status, _, payload = request("/api/files/nosuchfile", headers=box.alice)
    assert status == 404 and payload == {"status": "error", "error": "File not found"}
    status, _, payload = request(f"/api/files/{box.file_id}", method="DELETE", headers=box.alice)
    assert status in (403, 404) and "bob.txt" not in json.dumps(payload)


@pytest.mark.parametrize("schema", [True, False])
def test_broken_policy_record_detail_is_503_without_detail_whatever_the_id(box, schema):
    """With no schema file, the record lookup itself loads the policy (to tell a known
    collection from an unknown one) and answered the parse error as a 400."""
    if not schema:
        _drop_contacts_schema(box.data_dir)
    _corrupt_policy(box.data_dir)
    for path in ("/collections/contacts/records/2", "/collections/contacts/records/999",
                 "/collections/nosuch/records/1"):
        for who in ([], box.alice):
            status, _, payload = request(path, headers=who)
            assert status == 503, (path, payload)
            assert payload["code"] == "permission_policy_unavailable" and "error_detail" not in payload
            assert "JSON" not in json.dumps(payload)
    # the admin token still reads by id (with a schema; without one the lookup needs the policy)
    status, _, payload = request("/collections/contacts/records/2", headers=ADMIN)
    assert status == (200 if schema else 400), payload


# ---- a token that is not ASCII is refused cleanly ---------------------------------------------


@pytest.mark.parametrize("value", ["Bearer \xe9\xe9", "Token \xe9" + "e" * 31, "Bearer dbk_\xe9"])
def test_a_non_ascii_authorization_header_is_refused_not_a_500(box, value):
    """hmac.compare_digest raises TypeError for non-ASCII str, which answered 500."""
    for path in ("/objects/secret_runner", "/collections/contacts/records"):
        status, _, body = raw_request(path, headers=[("authorization", value)])
        assert status in (401, 403), (path, status, body)
        _no_secret(body)
    status, _, _ = raw_request("/permissions/status", headers=[("authorization", value)])
    assert status == 401
    cookie = [("cookie", f"{object_server.SESSION_COOKIE_NAME}=\xe9\xe9")]
    status, _, _ = raw_request("/objects/secret_runner", headers=cookie)
    assert status in (401, 403)


# ---- only the admin TOKEN acts while the policy cannot be read ------------------------------


def test_session_admin_gates_refuse_while_the_policy_cannot_be_read(box, monkeypatch):
    """The policy names which roles are admin. Falling back to the default
    (admin, superuser) when it cannot be read let a session user whose identity
    roles say "admin" through the admin gates even if the real policy says otherwise."""
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    object_permission_store.replace_policy({**POLICY, "admin_roles": ["owner"]}, base_dir=box.data_dir)
    object_identity.create_user({"user_id": "mallory", "roles": ["admin"]}, base_dir=box.data_dir)
    created = object_identity.create_session({"user_id": "mallory"}, base_dir=box.data_dir)
    mallory = [("authorization", f"Bearer {created['token']}")]
    status, _, _ = request("/permissions/status", headers=mallory)
    assert status == 401  # healthy: "admin" is not an admin role here
    _corrupt_policy(box.data_dir)
    status, _, _ = request("/permissions/status", headers=mallory)
    assert status == 401
    status, _, _ = request("/permissions/status", headers=ADMIN)
    assert status == 200


# ---- the composed surfaces under drift: websocket, MCP, AI-chat tools -----------------------


def _ws_session(headers, messages):
    """Connect to /ws over the ASGI websocket path, send `messages`, return what came back."""
    from test_object_realtime import _WS, _settle

    async def body():
        ws = _WS(headers)
        task = asyncio.ensure_future(object_server.app(ws.scope, ws.receive, ws.send))
        await ws.to_server.put({"type": "websocket.connect"})
        await _settle()
        for message in messages:
            await ws.to_server.put({"type": "websocket.receive", "text": json.dumps(message)})
            await _settle()
        await ws.to_server.put({"type": "websocket.disconnect"})
        await asyncio.wait_for(task, timeout=2)
        return ws

    return asyncio.run(body())


def _subscribed(ws):
    replies = [t for t in ws.texts() if t.get("type") == "subscribed"]
    return replies[-1]["collections"] if replies else None


def test_websocket_subscribe_over_the_wire_follows_the_policy_and_its_drift(box, monkeypatch):
    subscribe = {"action": "subscribe", "collections": ["contacts", "secret_notes"]}
    ws = _ws_session(box.alice, [subscribe])
    assert "websocket.accept" in ws.kinds() and _subscribed(ws) == ["contacts"]

    _corrupt_policy(box.data_dir)  # cannot decide: subscribes to nothing
    ws = _ws_session(box.alice, [subscribe])
    assert _subscribed(ws) == []
    object_permission_store.replace_policy(POLICY, base_dir=box.data_dir)

    _break_users_file(box.data_dir)  # cannot check the session: try again later
    ws = _ws_session(box.alice, [subscribe])
    assert "websocket.accept" not in ws.kinds()
    assert ws.sent[-1] == {"type": "websocket.close", "code": 1013}
    _repair_users_file(box.data_dir)

    _expire_every_session(monkeypatch)  # the last session expired: anonymous is refused
    ws = _ws_session(box.alice, [subscribe])
    assert "websocket.accept" not in ws.kinds()


def _mcp_call(name, arguments, headers):
    status, _, payload = request(
        "/api/mcp", method="POST", headers=headers,
        body=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}).encode(),
    )
    return status, payload


def test_mcp_under_a_broken_policy_admits_only_the_admin_token(box, monkeypatch):
    monkeypatch.setenv(object_server.SESSION_ADMIN_GATES_ENV, "true")
    object_identity.create_user({"user_id": "root", "roles": ["admin"]}, base_dir=box.data_dir)
    root = [("authorization",
             f"Bearer {object_identity.create_session({'user_id': 'root'}, base_dir=box.data_dir)['token']}")]
    args = {"collection": "contacts"}
    status, payload = _mcp_call("list_records", args, root)
    assert status == 200 and "Bob note" in json.dumps(payload)  # healthy: an admin-role session
    status, payload = _mcp_call("list_records", args, box.alice)
    assert status == 401 and "Bob note" not in json.dumps(payload)

    _corrupt_policy(box.data_dir)
    for who in (root, box.alice, []):
        status, payload = _mcp_call("list_records", args, who)
        assert status == 401, payload
        _no_secret(json.dumps(payload).encode())
    status, payload = _mcp_call("list_records", args, ADMIN)
    assert status == 200 and "Bob note" in json.dumps(payload)  # the repair path


def test_ai_chat_tools_under_a_broken_policy_get_the_503_and_no_data(box, monkeypatch):
    import object_service_keys
    from test_object_ai import anthropic_text_response, anthropic_tool_response

    monkeypatch.setenv(object_server.AI_CHAT_ENABLED_ENV, "true")
    # as installed by app-settings: the usage row is written after the turn
    _write_schema(box.data_dir, "ai_usage", {"fields": [{"name": "id"}, {"name": "owner_id"}]})
    object_service_keys.set_service_key("alice", "anthropic", "sk-test", base_dir=box.data_dir)
    responses = [
        anthropic_tool_response("global_search", {"query": "note"}),
        anthropic_tool_response("get_feed", {}),
        anthropic_text_response("done"),
    ]
    monkeypatch.setenv(object_server.FEED_ENABLED_ENV, "true")
    sent_bodies = []

    class FakeResponse:
        def __init__(self, status, body):
            self.status, self._body = status, body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_transport(request_obj, timeout=None):
        sent_bodies.append(request_obj.data or b"")
        return FakeResponse(*responses.pop(0))

    monkeypatch.setattr(object_server.urllib.request, "urlopen", fake_transport)
    _corrupt_policy(box.data_dir)
    status, _, chat = request(
        "/api/ai/chat", method="POST",
        body=json.dumps({"message": "find notes", "tools": ["global_search", "get_feed"]}).encode(),
        headers=box.alice + [("content-type", "application/json")],
    )
    assert status == 200, chat
    assert [call["http_status"] for call in chat["tool_calls"]] == [503, 503]
    for body in sent_bodies:  # nothing private, and no parse error, went to the provider
        _no_secret(body)
        assert b"JSON" not in body.replace(b"application/json", b"")
