"""An admin-token GET never answers 500 because the box's own files are broken.

The Scroll operator console opens /admin/status and /permissions/policy to
find and repair a bad policy. Both used to crash with an unhandled
ValueError. This sweep calls every admin-gated GET route with the admin token
in each broken state (and once with a healthy box, to prove the route list is
real) and holds: no 500. A route answers its normal 200, or a deliberate,
documented error (400 for a schema the broken state cannot be checked
against, 503 with error_detail for collection search/membership when the
policy cannot be read). Non-admin behaviour stays what it was.
"""
from __future__ import annotations

import json
import os

import pytest

import object_identity
import object_permission_store
import object_server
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
            "reason": "contacts",
        }
    ],
}

# (path, query_string): every admin-gated GET route family.
ROUTES = [
    ("/health", "metrics=true"),
    ("/health", ""),
    ("/admin/status", ""),
    ("/admin/storage", ""),
    ("/admin/changes", ""),
    ("/admin/ops", ""),
    ("/admin/backups", ""),
    ("/admin/backups/scheduled", ""),
    ("/admin/files", ""),
    ("/admin/files/runner", ""),
    ("/admin/reconciles", ""),
    ("/admin/objects", ""),
    ("/admin/objects/runner", ""),
    ("/admin/collections", ""),
    ("/admin/collections/contacts", ""),
    ("/admin/collections/contacts/records", ""),
    ("/admin/collections/contacts/records/1", ""),
    ("/admin/collections/contacts/changes", ""),
    ("/admin/collections/contacts/records/1/changes", ""),
    ("/admin/schemas", ""),
    ("/admin/schemas/contacts", ""),
    ("/admin/identity/accounts", ""),
    ("/admin/identity/users", ""),
    ("/admin/identity/sessions", ""),
    ("/daemon/status", ""),
    ("/daemon/scheduler/tasks", ""),
    ("/daemon/queue/messages", ""),
    ("/identity", ""),
    ("/identity/accounts", ""),
    ("/identity/users", ""),
    ("/identity/users/alice", ""),
    ("/identity/users/alice/api-keys", ""),
    ("/identity/sessions", ""),
    ("/permissions/policy", ""),
    ("/permissions/status", ""),
    ("/permissions/audit", ""),
    ("/permissions/unshipped", ""),
    ("/events", ""),
    ("/events/deliveries", ""),
    ("/events/subscriptions", ""),
    ("/packages", ""),
    ("/packages/app-counter", ""),
    ("/packages/app-counter/changes", ""),
    ("/objects", ""),
    ("/objects/runner", ""),
    ("/objects/runner", "source=true&format=json"),
    ("/objects/runner", "state=true"),
    ("/objects/runner", "versions=true"),
    ("/objects/runner", "logs=true&format=json"),
    ("/objects/runner", "metadata=true"),
    ("/objects/runner", "files=true"),
    ("/objects/runner", "changes=true"),
    ("/objects/runner", "source_changes=true"),
    ("/collections", ""),
    ("/collections/contacts", ""),
    ("/collections/contacts/records", ""),
    ("/collections/contacts/records/1", ""),
    ("/collections/contacts/changes", ""),
    ("/schemas", ""),
    ("/schemas/contacts", ""),
    ("/api/search", "q=Ada"),
    ("/api/schema/contacts", ""),
    ("/api/flags", ""),
    ("/prefs", ""),
]


def _policy_file(data_dir):
    return data_dir / "permissions" / "policy.json"


def _drop_policy_cache():
    object_permission_store._POLICY_CACHE.clear()


def _break_invalid_json(data_dir):
    _policy_file(data_dir).write_text("{ broken")


def _break_access_mode(data_dir):
    _policy_file(data_dir).write_text(json.dumps({"access_mode": "nonsense", "rules": []}))


def _break_policy_directory(data_dir):
    path = _policy_file(data_dir)
    path.unlink()
    path.mkdir()


def _break_policy_chmod(data_dir):
    if os.geteuid() == 0:
        pytest.skip("chmod 000 does not stop root")
    _policy_file(data_dir).chmod(0)


def _directory_in_place(name):
    def _break(data_dir):
        path = data_dir / "identity" / name
        if path.exists():
            path.unlink()
        path.mkdir(parents=True, exist_ok=True)

    return _break


STATES = {
    "healthy": None,
    "policy_invalid_json": _break_invalid_json,
    "policy_bad_access_mode": _break_access_mode,
    "policy_is_directory": _break_policy_directory,
    "policy_chmod_000": _break_policy_chmod,
    "users_unreadable": _directory_in_place("users.tsv"),
    "sessions_unreadable": _directory_in_place("sessions.tsv"),
    "api_keys_unreadable": _directory_in_place("api_keys.tsv"),
}


@pytest.fixture
def box(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    for name in (
        object_server.PERMISSION_AUDIT_ENV,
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
    object_permission_store.replace_policy(POLICY, base_dir=data_dir)
    schema = data_dir / "schemas" / "contacts.json"
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text(
        json.dumps({"fields": [{"name": "id"}, {"name": "name"}], "search": {"fields": ["name"]}})
    )
    write_records(data_dir, "contacts", "id\tname\n1\tAda\n")
    write_source(
        tmp_path / "objects" / "runner.py",
        "def GET(request):\n    return {'ran': True}\n",
    )
    object_identity.create_user({"user_id": "alice", "email": "alice@example.org"}, base_dir=data_dir)
    created = object_identity.create_session({"user_id": "alice"}, base_dir=data_dir)
    _drop_policy_cache()
    return data_dir, created["token"]


def _sweep(headers):
    results = {}
    for path, query in ROUTES:
        try:
            status, _, body = raw_request(path, query_string=query, headers=headers)
        except Exception as exc:  # an unhandled error is a 500 under any ASGI server
            status, body = 500, f"{type(exc).__name__}: {exc}".encode()
        results[(path, query)] = (status, body)
    return results


def _is_503_with_detail(status, body):
    if status != 503:
        return False
    try:
        return bool(json.loads(body).get("error_detail"))
    except ValueError:
        return False


@pytest.mark.parametrize("state", list(STATES))
def test_admin_token_gets_no_500_from_any_admin_route(box, state):
    data_dir, _ = box
    breaker = STATES[state]
    if breaker is not None:
        breaker(data_dir)
        _drop_policy_cache()
    results = _sweep(ADMIN)
    table = os.environ.get("SWEEP_TABLE")
    if table:
        with open(table, "a") as handle:
            for (path, query), (status, _) in results.items():
                handle.write(f"{state}\t{path}?{query}\t{status}\n")
    crashed = {
        f"{key[0]}?{key[1]}": (status, body[:90].decode("utf-8", "replace"))
        for key, (status, body) in results.items()
        if status >= 500 and not _is_503_with_detail(status, body)
    }
    assert not crashed, crashed
    if state == "healthy":
        not_ok = {key: status for key, (status, _) in results.items() if status != 200}
        assert not not_ok, not_ok
    else:
        for key, (status, body) in results.items():
            assert status in (200, 400, 404, 503), (key, status, body[:200])


def test_admin_status_reports_a_broken_policy_instead_of_crashing(box):
    data_dir, _ = box
    _break_invalid_json(data_dir)
    _drop_policy_cache()
    status, _, payload = request("/admin/status", headers=ADMIN)
    assert status == 200, payload
    assert payload["permissions"]["mode"] == "enforced"
    assert any("Permission policy file is invalid" in a for a in payload["alerts"]), payload["alerts"]
    assert payload["permissions"]["policy"]["valid"] is False
    assert payload["inventory"]["objects"] >= 1


def test_policy_get_returns_a_repairable_body_for_admin_only(box):
    data_dir, alice = box
    _break_invalid_json(data_dir)
    _drop_policy_cache()
    status, _, payload = request("/permissions/policy", headers=ADMIN)
    assert status == 200, payload
    assert payload["status"] == "ok"
    assert payload["policy"] is None
    assert "invalid JSON" in payload["error"]
    assert payload["raw"] == "{ broken"
    assert payload["raw_truncated"] is False
    # the repair works, and GET then returns the policy with no error
    status, _, repaired = request(
        "/permissions/policy", method="PUT", body=json.dumps(POLICY).encode(), headers=ADMIN
    )
    assert status == 200, repaired
    status, _, payload = request("/permissions/policy", headers=ADMIN)
    assert payload["policy"]["access_mode"] == "role_based"
    assert "error" not in payload and "raw" not in payload
    # non-admin: never the file's text or the error
    _break_invalid_json(data_dir)
    _drop_policy_cache()
    status, _, payload = request("/permissions/policy", headers=[("authorization", f"Bearer {alice}")])
    assert status in (401, 403, 503)
    assert "{ broken" not in json.dumps(payload)
    assert "raw" not in payload and "error_detail" not in payload
    status, _, payload = request(
        "/collections/contacts/records", headers=[("authorization", f"Bearer {alice}")]
    )
    assert status == 503 and "error_detail" not in payload
    assert payload["code"] == "permission_policy_unavailable"
    status, _, payload = request("/permissions/policy")
    assert status in (401, 403, 503) and "raw" not in payload


def test_policy_raw_is_bounded_and_omitted_when_unreadable(box):
    data_dir, _ = box
    _policy_file(data_dir).write_text("{" + "x" * (70 * 1024))
    _drop_policy_cache()
    status, _, payload = request("/permissions/policy", headers=ADMIN)
    assert status == 200 and payload["policy"] is None
    assert payload["raw_truncated"] is True and len(payload["raw"]) == 64 * 1024
    _break_policy_directory(data_dir)
    _drop_policy_cache()
    status, _, payload = request("/permissions/policy", headers=ADMIN)
    assert status == 200 and payload["policy"] is None and payload["error"]
    assert "raw" not in payload


@pytest.mark.parametrize("state", [name for name in STATES if name != "healthy"])
def test_non_admin_never_sees_detail_or_a_500_in_a_broken_state(box, state):
    data_dir, alice = box
    STATES[state](data_dir)
    _drop_policy_cache()
    for headers in ([], [("authorization", f"Bearer {alice}")]):
        for key, (status, body) in _sweep(headers).items():
            assert status in (200, 401, 403, 404, 503), (state, key, status, body[:120])
            text = body.decode("utf-8", "replace")
            assert "error_detail" not in text and '"raw"' not in text, (state, key, text[:200])
            assert str(data_dir) not in text, (state, key)


def test_identity_file_unreadable_is_a_503_with_detail_for_the_admin(box):
    data_dir, _ = box
    _directory_in_place("users.tsv")(data_dir)
    status, _, payload = request("/identity/users", headers=ADMIN)
    assert status == 503 and payload["code"] == "identity_store_unavailable"
    assert "could not be read" in payload["error_detail"]
