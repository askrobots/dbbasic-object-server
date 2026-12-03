"""A fresh box with enforcement requested starts fail-closed, never open, never bricked.

Commit 7994543 made a requested-but-blocked enforcement refuse to start,
because the alternative was worse: requests ran unenforced (audit/shadow
mode) while the operator believed customers were fenced. But two fresh-box
states were "blocked" only because the readiness gate was written for a
running site, and both are states every new box passes through:

- the one-click install (scripts/one-click-install.sh): the starting apps' package
  rules, password login on, enforcement on, an admin token, and no users yet; the
  first admin arrives through /setup. "No non-admin identity path" counted
  users, so the box never came up.
- an empty data directory (no policy file) that the operator bootstraps
  with the admin token, as Scroll's sandbox does: the default policy grants
  nothing, so "no allow grants" blocked it as well.

Neither blocker describes a box that would run open if enforced: an empty
policy enforced means non-admins are denied, which is the safe outcome; a
sign-in path with no users yet means the first user is still to come. So
both now start with enforcement EFFECTIVE, the admin token (and /setup) as
the way in.

Since then requested enforcement is always effective (readiness is
diagnostics only, test_enforcement_fail_closed), so the one refusal left is
no admin token. A box with no sign-in mechanism configured at all starts
too, enforced, with a WARNING naming the fresh-box order: only the admin
token and public grants get in, which is safe.
"""
from __future__ import annotations

import asyncio
import json
import re
import urllib.parse

import pytest

import object_identity_sources
import object_permission_store
import object_server
import object_setup
from test_object_server import raw_request, request, write_records, write_source

TOKEN = "f" * 32
PASSWORD = "correct horse battery"
ADMIN = [("authorization", f"Token {TOKEN}")]


def run_lifespan():
    sent = []
    inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

    async def receive():
        return inbox.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(object_server._handle_lifespan(receive, send))
    return sent[0]


def _clean_env(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    monkeypatch.setenv(object_server.DATA_DIR_ENV, str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    for name in (
        object_server.ADMIN_TOKEN_ENV,
        object_server.PERMISSION_ENFORCEMENT_ENV,
        object_server.PERMISSION_AUDIT_ENV,
        object_server.ALLOW_BLOCKED_ENFORCEMENT_START_ENV,
        object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV,
        object_server.PERMISSION_TRUST_HEADERS_ENV,
        object_server.SESSION_LOGIN_ENV,
        object_server.PASSWORD_LOGIN_ENV,
        object_identity_sources.IDENTITY_VERIFY_URL_ENV,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(object_server, "PASSWORD_LOGIN_FAILURE_DELAY_SECONDS", 0)
    return data_dir


def _one_click_env(monkeypatch):
    """The environment scripts/one-click-install.sh writes (set_env lines), plus install.sh's admin token."""
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.COOKIE_SECURE_ENV, "true")
    monkeypatch.setenv(object_server.RATE_LIMIT_TRUST_PROXY_HEADERS_ENV, "true")


def _post_form(path, form, headers=()):
    return raw_request(path, method="POST", body=urllib.parse.urlencode(form).encode(),
                       headers=[("content-type", "application/x-www-form-urlencoded"), *headers])


def _session_cookie(set_cookie: bytes) -> tuple[str, str]:
    pair = set_cookie.decode().split(";", 1)[0]
    assert pair.startswith(object_server.SESSION_COOKIE_NAME + "=")
    return ("cookie", pair)


@pytest.fixture
def one_click_box(tmp_path, monkeypatch):
    """The one-click installer's exact state after its last step, before anyone opens /setup."""
    data_dir = _clean_env(monkeypatch, tmp_path)
    # what the installer does, in its order: setup code hash in, policy saved (a stand-in for the apps' rules), env written
    code = object_setup.new_code()
    path = object_setup.code_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(object_setup.code_hash(code) + "\n", encoding="ascii")
    object_permission_store.replace_policy(object_permission_store.starter_policy_payload(),
                                           base_dir=data_dir)
    _one_click_env(monkeypatch)
    write_records(data_dir, "contacts", "id\tname\n1\tAlice\n")
    write_source(tmp_path / "objects" / "site" / "home.py", "def GET(request):\n    return {'ok': True}\n")
    write_source(tmp_path / "objects" / "secret" / "runner.py", "def GET(request):\n    return {'ran': True}\n")
    return data_dir, code


# ---- Case A: the one-click install ------------------------------------------------


def test_one_click_box_starts_with_enforcement_effective_before_anyone_signs_up(one_click_box):
    assert run_lifespan()["type"] == "lifespan.startup.complete"
    assert object_server._permission_enforcement_enabled() is True
    assert object_server._permission_enforcement_blocked() is False
    assert object_server._permission_enforcement_problems() == []


def test_waiting_one_click_box_answers_anonymous_only_on_health_and_setup(one_click_box):
    for path in ("/objects/site_home", "/objects/secret_runner", "/collections/contacts/records",
                 "/collections/dbbasic_probe/records", "/identity/users", "/login"):
        status, _, body = raw_request(path)
        assert status == 503, path
        assert json.loads(body)["setup"] == "/setup"
    status, _, body = raw_request("/health")
    assert status == 200 and json.loads(body)["setup"] == "waiting"
    status, _, body = raw_request("/setup", headers=[("accept", "text/html")])
    assert status == 200 and b'name="code"' in body


def test_waiting_one_click_box_still_answers_the_admin_token(one_click_box):
    status, _, _ = raw_request("/identity/users", headers=ADMIN)
    assert status == 200
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and payload["records"] == [{"id": "1", "name": "Alice"}]


def test_after_setup_the_owner_signs_in_and_enforcement_holds_for_everyone_else(one_click_box):
    data_dir, code = one_click_box
    assert run_lifespan()["type"] == "lifespan.startup.complete"

    status, headers, _ = _post_form("/setup", {"code": code, "email": "owner@example.org",
                                               "password": PASSWORD})
    assert status == 303 and not object_setup.waiting(data_dir)
    status, headers, _ = _post_form("/login", {"email": "owner@example.org", "password": PASSWORD})
    assert status == 303
    owner = [_session_cookie(headers[b"set-cookie"])]

    # the owner (admin role) and the admin token reach what the policy grants nobody else
    for who in (owner, ADMIN):
        status, _, payload = request("/collections/contacts/records", headers=who)
        assert status == 200 and payload["records"] == [{"id": "1", "name": "Alice"}]
        status, _, payload = request("/objects/secret_runner", headers=who)
        assert status == 200 and payload == {"ran": True}

    # anonymous: exactly the starter grants, and enforced (403), not shadow (200)
    status, _, payload = request("/objects/site_home")
    assert status == 200 and payload == {"ok": True}
    status, _, payload = request("/collections/contacts/records")
    assert status == 403, payload
    status, _, payload = request("/objects/secret_runner")
    assert status == 403, payload
    assert object_server._permission_enforcement_enabled() is True


def test_restarting_after_setup_still_starts(one_click_box):
    data_dir, code = one_click_box
    object_setup.complete(code, "owner@example.org", PASSWORD, base_dir=data_dir)
    assert run_lifespan()["type"] == "lifespan.startup.complete"
    assert object_server._permission_enforcement_enabled() is True


# ---- Case B: an empty data directory bootstrapped with the admin token -------------------


@pytest.fixture
def empty_box(tmp_path, monkeypatch):
    """No policy file at all; enforcement, password login and an admin token (Scroll's sandbox)."""
    data_dir = _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(object_server.PASSWORD_LOGIN_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    write_records(data_dir, "contacts", "id\tname\n1\tAlice\n")
    write_source(tmp_path / "objects" / "site" / "home.py", "def GET(request):\n    return {'ok': True}\n")
    assert not object_permission_store.policy_path(data_dir).exists()
    return data_dir


def test_empty_box_starts_fail_closed(empty_box):
    assert run_lifespan()["type"] == "lifespan.startup.complete"
    assert object_server._permission_enforcement_enabled() is True
    assert object_server._permission_enforcement_blocked() is False


def test_empty_box_denies_anonymous_everything_and_the_admin_token_everything_allowed(empty_box):
    for path in ("/objects/site_home", "/collections/contacts/records"):
        status, _, payload = request(path)
        assert status == 403, (path, payload)
    status, _, payload = request("/objects/site_home", headers=ADMIN)
    assert status == 200 and payload == {"ok": True}
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and payload["records"] == [{"id": "1", "name": "Alice"}]


def test_empty_box_bootstraps_over_the_api_with_the_admin_token(empty_box):
    """The sandbox's order: start, make a superuser, then give the box a policy over the API."""
    body = json.dumps({"user_id": "boss", "email": "boss@example.org", "roles": ["superuser"]}).encode()
    status, _, payload = request("/identity/users", method="POST", body=body, headers=ADMIN)
    assert status in (200, 201), payload
    policy = json.dumps(object_permission_store.starter_policy_payload()).encode()
    status, _, payload = request("/permissions/policy", method="PUT", body=policy, headers=ADMIN)
    assert status == 200, payload
    status, _, payload = request("/objects/site_home")
    assert status == 200 and payload == {"ok": True}
    status, _, _ = request("/collections/contacts/records")
    assert status == 403


def test_empty_policy_is_reported_as_deny_all_not_as_a_blocker(empty_box):
    status, _, payload = request("/permissions/status", headers=ADMIN)
    assert status == 200
    assert payload["readiness"] == {"can_enable_enforcement": True, "blockers": []}
    assert payload["permissions"]["enforcement_enabled"] is True
    assert any("no allow grants" in w and "denied" in w for w in payload["warnings"])


# ---- what still refuses -----------------------------------------------------------------


def test_identity_source_only_box_still_starts(tmp_path, monkeypatch):
    data_dir = _clean_env(monkeypatch, tmp_path)
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_URL_ENV, "https://auth.example.com/verify/")
    monkeypatch.setenv(object_identity_sources.IDENTITY_VERIFY_SECRET_ENV, "test-shared-secret-0123")
    monkeypatch.setenv(object_identity_sources.IDENTITY_AUDIENCE_ENV, "box-test.example")
    object_permission_store.replace_policy(
        {"access_mode": "registered",
         "rules": [{"effect": "allow", "principal": "authenticated", "actions": ["read"],
                    "collection": "contacts"}]},
        base_dir=data_dir,
    )
    assert run_lifespan()["type"] == "lifespan.startup.complete"
    assert object_server._permission_enforcement_enabled() is True


def test_one_click_box_without_an_admin_token_still_refuses(one_click_box, monkeypatch):
    monkeypatch.delenv(object_server.ADMIN_TOKEN_ENV)
    sent = run_lifespan()
    assert sent["type"] == "lifespan.startup.failed"
    assert object_server.ADMIN_TOKEN_ENV in sent["message"] and "Set it and start again" in sent["message"]


def test_empty_box_with_no_sign_in_mechanism_starts_enforced_and_names_the_bootstrap_order(
    empty_box, monkeypatch, capsys
):
    """No password login, trusted headers, session login or identity source: probably a
    misconfiguration, but enforced it is safe (the admin token and public grants only). It used
    to refuse to start; now it starts with a WARNING that says how a fresh box is meant to be
    started, and the admin token can still make users, mint sessions and save a policy."""
    monkeypatch.delenv(object_server.PASSWORD_LOGIN_ENV)
    sent = run_lifespan()
    assert sent["type"] == "lifespan.startup.complete"
    err = capsys.readouterr().err
    assert "WARNING" in err and "Permission enforcement is ON" in err
    assert "No non-admin sign-in path" in err
    assert object_server.PASSWORD_LOGIN_ENV in err
    assert "starter_policy_payload" in err and "before the first start" in err
    status, _, payload = request("/collections/contacts/records")
    assert status == 403, payload
    status, _, payload = request("/collections/contacts/records", headers=ADMIN)
    assert status == 200 and payload["records"] == [{"id": "1", "name": "Alice"}]
    status, _, payload = request("/health")
    assert status == 200


# ---- the one-click script saves no starter policy; its policy is the starting apps' rules -----------


def test_one_click_script_no_longer_saves_a_starter_policy():
    from pathlib import Path
    script = (Path(__file__).resolve().parents[1] / "scripts" / "one-click-install.sh").read_text()
    assert "starter_policy_payload" not in script
    assert "replace_policy" not in script


def test_one_click_starting_apps_alone_leave_a_non_empty_all_package_policy(tmp_path):
    from pathlib import Path
    import object_packages
    root = Path(__file__).resolve().parents[1]
    script = (root / "scripts" / "one-click-install.sh").read_text()
    apps = re.findall(r'"(app-[a-z-]+)"', re.search(r'for app in \(([^)]*)\):', script).group(1))
    for app in apps:
        object_packages.install_package(app, root=root / "packages", base_dir=tmp_path,
                                        object_roots=[tmp_path / "objects"], allow_replace=True)
    policy = object_permission_store.load_policy(base_dir=tmp_path) \
        if hasattr(object_permission_store, "load_policy") else None
    data = json.loads((tmp_path / "permissions" / "policy.json").read_text())
    rules = (data.get("policy") or data)["rules"]
    assert rules and all(rule.get("package") for rule in rules)
