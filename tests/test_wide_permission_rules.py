"""A wide allow rule is visible, not silently left in force.

The starter policy used to ship an allow for `registered` on read and execute
with no collection and no object_id (see tests/test_starter_policy_scope.py).
A box that started from it still has the rule, and nothing may remove it for
the operator: it carries no `package` tag, so a package upgrade's retraction
never touches it, and the server does not delete an operator's rule on its
own. What it can do is say so -- in GET /permissions/unshipped and in the
startup log -- and these tests pin that, plus the documented way out (read the
policy, drop the rule, write it back).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

import object_identity
import object_packages
import object_permission_store
import object_permissions
import object_server

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"

# The rule the starter policy used to ship, as an existing box holds it.
LEGACY_RULE = {
    "effect": "allow", "principal": "registered", "actions": ["read", "execute"],
    "reason": "signed-in users can read and run objects",
}


def rule(**kwargs):
    base = {"effect": "allow", "principal": "registered", "actions": ["read"]}
    return object_permissions.rule_from_dict({**base, **kwargs})


# ---- what counts as wide ----------------------------------------------------


@pytest.mark.parametrize("payload", [
    {"principal": "registered"},
    {"principal": "public", "actions": ["execute"]},
    {"principal": "registered", "actions": ["read", "execute"], "row_filter": {"owner_id": "$user_id"}},
])
def test_an_allow_for_everyone_signed_in_or_not_that_names_no_resource_is_wide(payload):
    why = object_permissions.wide_rule_reason(rule(**payload))
    assert why and "EVERY object and collection" in why and "\n" not in why


@pytest.mark.parametrize("payload", [
    {"collection": "notes"},
    {"object_id": "site_home", "actions": ["execute"]},
    {"collection": "notes", "object_id": "site_home"},
    {"principal": "role:manager"},
    {"principal": "owner"},
    {"principal": "user:42"},
    {"effect": "deny"},
])
def test_a_rule_that_names_a_resource_or_is_not_for_everyone_is_not_wide(payload):
    assert object_permissions.wide_rule_reason(rule(**payload)) is None


def test_the_explanation_names_who_and_what():
    why = object_permissions.wide_rule_reason(object_permissions.rule_from_dict(LEGACY_RULE))
    assert "every signed-in user" in why and "execute, read" in why


# ---- a box that still has it ------------------------------------------------


class Box:
    def __init__(self, tmp_path, monkeypatch, *, wide):
        self.data = tmp_path / "data"
        self.root = tmp_path / "objects"
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(PACKAGES_ROOT))
        monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
        monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES", "DBBASIC_PRIVATE_PACKAGES_DIR"):
            monkeypatch.delenv(name, raising=False)
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]
        payload = object_permission_store.starter_policy_payload()
        if wide:
            payload["rules"].insert(4, dict(LEGACY_RULE))
        object_permission_store.replace_policy(payload, self.data)
        for package in ("app-finance", "app-payments", "app-invoices", "app-billing"):
            object_packages.install_package(
                package, root=PACKAGES_ROOT, base_dir=self.data, object_roots=[self.root])
        self.user("probe-user")

    def user(self, user_id):
        object_identity.create_user({"user_id": user_id, "roles": []}, base_dir=self.data)
        session = object_identity.create_session({"user_id": user_id}, base_dir=self.data)
        return [("authorization", f"Bearer {session['token']}")]

    def call(self, path, method="GET", payload=None, headers=()):
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        scope_headers = [(b"accept", b"application/json"), (b"content-type", b"application/json")]
        scope_headers += [(k.encode("latin-1"), v.encode("latin-1")) for k, v in headers]
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": method, "path": path, "query_string": b"",
                 "headers": scope_headers, "client": ("127.0.0.1", 12345)}
        asyncio.run(object_server.app(scope, receive, send))
        start = next(m for m in messages if m["type"] == "http.response.start")
        raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return start["status"], json.loads(raw.decode("utf-8"))


def test_the_unshipped_report_flags_the_wide_rule_and_only_that_one(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch, wide=True)
    alice = box.user("alice")
    assert box.call("/permissions/unshipped", headers=alice)[0] in (401, 403)

    status, body = box.call("/permissions/unshipped", headers=box.admin)
    assert status == 200
    flagged = [entry for entry in body["rules"] if "wide" in entry]
    assert [(e["index"], e["state"], e["package"], e["rule"]["reason"]) for e in flagged] == [
        (4, "operator", None, LEGACY_RULE["reason"])]
    assert "EVERY object and collection" in flagged[0]["wide"]
    assert [(w["index"], w["package"]) for w in body["wide_rules"]] == [(4, None)]
    assert body["wide_rules"][0]["why"] == flagged[0]["wide"]
    # The rest of the report is what it was: the starter rules are unshipped
    # operator rules and carry no flag.
    assert {e["state"] for e in body["rules"]} == {"operator"}
    assert len(body["rules"]) == 6


def test_a_fresh_box_has_nothing_wide(tmp_path, monkeypatch):
    box = Box(tmp_path, monkeypatch, wide=False)
    status, body = box.call("/permissions/unshipped", headers=box.admin)
    assert status == 200
    assert body["wide_rules"] == [] and not any("wide" in entry for entry in body["rules"])


def test_a_wide_rule_a_package_ships_is_still_reported(tmp_path, monkeypatch):
    """A rule a package ships is not in `rules` (it is the package's), but it
    is no less wide for that; `wide_rules` covers the whole policy."""
    box = Box(tmp_path, monkeypatch, wide=False)
    policy = object_permission_store.load_policy(box.data)
    tagged = object_permissions.rule_from_dict({**LEGACY_RULE, "package": "app-billing"})
    object_permission_store.save_policy(
        object_permissions.PermissionPolicy(
            access_mode=policy.access_mode, rules=policy.rules + (tagged,),
            roles=policy.roles, user_roles=policy.user_roles, admin_roles=policy.admin_roles),
        base_dir=box.data)
    status, body = box.call("/permissions/unshipped", headers=box.admin)
    assert status == 200
    assert [(w["package"], w["index"]) for w in body["wide_rules"]] == [("app-billing", len(policy.rules))]


def test_the_wide_rule_is_not_removed_for_the_operator_by_an_upgrade(tmp_path, monkeypatch):
    """The reason it is reported: no package install removes it."""
    box = Box(tmp_path, monkeypatch, wide=True)
    for package in ("app-finance", "app-payments", "app-invoices", "app-billing"):
        object_packages.install_package(
            package, root=PACKAGES_ROOT, base_dir=box.data, object_roots=[box.root],
            allow_replace=True)
    rules = object_permission_store.load_policy(box.data).rules
    assert sum(1 for r in rules if object_permissions.wide_rule_reason(r)) == 1


def test_the_startup_log_names_the_wide_rule(tmp_path, monkeypatch, capsys):
    Box(tmp_path, monkeypatch, wide=True)
    object_server._note_wide_permission_rules()
    err = capsys.readouterr().err
    assert "WIDE permission rule #4" in err
    assert LEGACY_RULE["reason"] in err and "GET /permissions/unshipped" in err


def test_the_startup_log_is_quiet_on_a_fresh_box_and_when_checks_are_off(tmp_path, monkeypatch, capsys):
    Box(tmp_path, monkeypatch, wide=False)
    object_server._note_wide_permission_rules()
    assert capsys.readouterr().err == ""

    object_permission_store.replace_policy(
        {"access_mode": "role_based", "rules": [LEGACY_RULE]}, tmp_path / "data")
    object_server._note_wide_permission_rules()
    assert "WIDE permission rule #0" in capsys.readouterr().err
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT")
    monkeypatch.delenv("DBBASIC_ENABLE_PERMISSION_AUDIT", raising=False)
    object_server._note_wide_permission_rules()
    assert capsys.readouterr().err == ""


def test_the_documented_removal_works_and_takes_the_reach_away(tmp_path, monkeypatch):
    """GET /permissions/policy, drop the rule, PUT it back: the user loses
    exactly what only the rule gave them and keeps what a package grants."""
    box = Box(tmp_path, monkeypatch, wide=True)
    alice = box.user("alice")
    assert box.call("/objects/system_billing_runner", method="POST", payload={}, headers=alice)[0] == 200
    assert box.call("/collections/billing_plans/records", headers=alice)[0] == 200

    status, body = box.call("/permissions/policy", headers=box.admin)
    assert status == 200
    policy = body["policy"]
    policy["rules"] = [r for r in policy["rules"]
                       if not (r["effect"] == "allow" and r["principal"] in ("registered", "public")
                               and not r.get("collection") and not r.get("object_id"))]
    status, body = box.call("/permissions/policy", method="PUT", payload={"policy": policy},
                            headers=box.admin)
    assert status == 200, body

    assert box.call("/objects/system_billing_runner", method="POST", payload={}, headers=alice)[0] == 403
    assert box.call("/collections/billing_plans/records", headers=alice)[0] == 200
    status, body = box.call("/permissions/unshipped", headers=box.admin)
    assert body["wide_rules"] == []
