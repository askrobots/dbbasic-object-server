"""The starter policy grants a signed-in user nothing a package did not.

`object_permission_store.starter_policy_payload()` is the policy a fresh
deployment starts with. It used to carry an allow rule for the `registered`
principal on `read` and `execute` with no collection and no object_id:

    {"effect": "allow", "principal": "registered",
     "actions": ["read", "execute"],
     "reason": "signed-in users can read and run objects"}

A rule with no resource matches every resource (`_resource_matches`), and
`check_permission` returns the first allow rule that matches, in policy order,
without comparing it with the others. So on a box that started from the
starter policy every signed-in account -- and with open signup that is anyone
with an email address -- could run every object (the billing runner, the
recurring-journal runner, the sweepers, every hook, the T&M invoice generator
the package restricts to `role:manager`) and read every collection (the email
outbox, scheduler runs, page views), and the row filters the packages ship on
`wallets`, `wallet_entries` and the rest decided nothing, because the broad
rule matched each row first.

The owner dropped the rule from their live box and the 31 pages they checked
did not change: what users need is granted by the packages. These tests run
a fresh box (starter policy first, then the real packages, enforcement on,
real sessions) and pin both halves: the reach the rule used to give is gone,
and what the packages grant still works.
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
import object_records
import object_server

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"


def _closure(names):
    ordered = []

    def visit(name):
        if name in ordered:
            return
        manifest = json.loads((PACKAGES_ROOT / name / "dbbasic-package.json").read_text())
        for dep in manifest.get("dependencies", []):
            visit(dep if isinstance(dep, str) else dep["id"])
        ordered.append(name)

    for name in names:
        visit(name)
    return ordered


class FreshBox:
    """What a new deployment is: the starter policy PUT first, packages
    installed after (their rules are appended), enforcement on."""

    def __init__(self, tmp_path, monkeypatch, *packages):
        self.data = tmp_path / "data"
        self.root = tmp_path / "objects"
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
        monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES", "DBBASIC_PACKAGES_DIR",
                     "DBBASIC_PRIVATE_PACKAGES_DIR"):
            monkeypatch.delenv(name, raising=False)
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]
        object_permission_store.replace_policy(
            object_permission_store.starter_policy_payload(), self.data)
        for package in _closure(packages):
            object_packages.install_package(
                package, root=PACKAGES_ROOT, base_dir=self.data, object_roots=[self.root])
        self.user("probe-user")          # enforcement needs a non-admin identity path

    def user(self, user_id, roles=()):
        object_identity.create_user(
            {"user_id": user_id, "roles": list(roles)}, base_dir=self.data)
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
        try:
            return start["status"], json.loads(raw.decode("utf-8"))
        except ValueError:
            return start["status"], raw.decode("utf-8", "replace")


def _enforced(box):
    status, body = box.call("/permissions/status", headers=box.admin)
    assert status == 200
    flags = body["permissions"]
    # A broken fixture must not read as a passing refusal below.
    assert flags["enforcement_enabled"] and not flags["enforcement_blocked"], flags


# ---- the policy itself ------------------------------------------------------


def test_the_starter_policy_has_no_allow_rule_that_names_no_resource():
    """No allow rule for `registered` or `public` without a collection or an
    object_id. Such a rule is every resource at once, and what it grants is
    then decided by nothing but who is signed in."""
    payload = object_permission_store.starter_policy_payload()
    wide = [rule for rule in payload["rules"]
            if rule["effect"] == "allow"
            and rule["principal"] in ("registered", "public")
            and not rule.get("collection") and not rule.get("object_id")]
    assert wide == []


def test_the_starter_policy_still_serves_the_public_pages_and_the_write_probe():
    """What the starter policy is for is kept, each as a rule that names its
    resource."""
    policy = object_permissions.policy_from_dict(
        object_permission_store.starter_policy_payload())
    anonymous = object_permissions.PermissionSubject.anonymous()
    alice = object_permissions.PermissionSubject(user_id="alice")

    for object_id in ("site_home", "system_dashboard", "system_write_probe"):
        assert object_permissions.check_permission(
            anonymous, "execute", policy=policy, object_id=object_id).allowed, object_id
    assert object_permissions.check_permission(
        anonymous, "read", policy=policy, collection="dbbasic_probe").allowed
    for action in ("create", "update", "delete"):
        assert object_permissions.check_permission(
            alice, action, policy=policy, collection="dbbasic_probe").allowed, action
        assert not object_permissions.check_permission(
            anonymous, action, policy=policy, collection="dbbasic_probe").allowed, action


def test_the_starter_policy_alone_grants_a_signed_in_user_nothing_else():
    policy = object_permissions.policy_from_dict(
        object_permission_store.starter_policy_payload())
    alice = object_permissions.PermissionSubject(user_id="alice")
    assert not object_permissions.check_permission(
        alice, "execute", policy=policy, object_id="system_billing_runner").allowed
    assert not object_permissions.check_permission(
        alice, "read", policy=policy, collection="email_outbox").allowed


# ---- a fresh box, over HTTP -------------------------------------------------


# Shipped objects no package rule lets a signed-in user run. Each is an
# operator or reaction object (a runner, a sweeper, a generator the package
# gives to `role:manager`); the first four are what the problem report named.
OPERATOR_OBJECTS = [
    ("app-billing", "system_billing_runner"),
    ("app-finance", "system_fin_recurring_runner"),
    ("app-runner", "system_run_sweeper"),
    ("app-invoices", "action_generate_tm_invoice"),
    ("app-billing", "site_customer_funds"),
]


@pytest.mark.parametrize("package_id,object_id", OPERATOR_OBJECTS, ids=[o for _, o in OPERATOR_OBJECTS])
def test_a_signed_in_user_cannot_run_an_object_no_package_grants_them(
        tmp_path, monkeypatch, package_id, object_id):
    box = FreshBox(tmp_path, monkeypatch, package_id)
    _enforced(box)
    alice = box.user("alice")

    method = "GET" if object_id.startswith("site_") else "POST"
    status, body = box.call(f"/objects/{object_id}", method=method, payload={}, headers=alice)
    assert status == 403, (status, body)

    # Control: the object is there and runs for the operator, so the 403
    # above is a permission verdict and not a missing route.
    status, body = box.call(f"/objects/{object_id}", method=method, payload={}, headers=box.admin)
    assert status not in (403, 404, 405), (status, body)


# Collections the packages that own them give no signed-in user a read of.
UNGRANTED_COLLECTIONS = [
    ("app-email", "email_outbox"),
    ("system-dashboard", "scheduler_runs"),
    ("app-analytics", "page_views"),
    ("app-shop", "carts"),
]


@pytest.mark.parametrize("package_id,collection", UNGRANTED_COLLECTIONS,
                         ids=[c for _, c in UNGRANTED_COLLECTIONS])
def test_a_signed_in_user_cannot_read_a_collection_no_package_grants_them(
        tmp_path, monkeypatch, package_id, collection):
    box = FreshBox(tmp_path, monkeypatch, package_id)
    _enforced(box)
    alice = box.user("alice")
    status, _ = box.call(f"/collections/{collection}/records", headers=alice)
    assert status == 403
    status, body = box.call(f"/collections/{collection}/records", headers=box.admin)
    assert status == 200, (status, body)       # control: the collection exists


def test_a_packages_row_filter_decides_what_a_signed_in_user_reads(tmp_path, monkeypatch):
    """The question the broad rule raised: does an unfiltered allow beat a
    package's `owner_id = $user_id` filter? It did. `check_permission` returns
    the FIRST matching allow rule and never compares it with the others; the
    starter rule matched every row of `wallets`, so the filter app-billing
    ships was never consulted and bob read alice's balance."""
    box = FreshBox(tmp_path, monkeypatch, "app-billing")
    _enforced(box)
    alice, bob = box.user("alice"), box.user("bob")
    object_records.create_collection_record(
        "wallets", {"id": "w-alice", "owner_id": "alice", "currency": "USD", "kind": "balance"},
        base_dir=box.data, preserve_read_only=True)

    status, body = box.call("/collections/wallets/records/w-alice", headers=alice)
    assert status == 200 and body["record"]["owner_id"] == "alice"      # control: the owner sees it

    status, _ = box.call("/collections/wallets/records/w-alice", headers=bob)
    assert status in (403, 404)
    status, body = box.call("/collections/wallets/records", headers=bob)
    assert status == 200 and body["records"] == []

    subject = object_permissions.PermissionSubject(user_id="bob")
    policy = object_permission_store.load_policy(box.data)
    assert not object_permissions.check_permission(
        subject, "read", policy=policy, collection="wallets",
        record={"id": "w-alice", "owner_id": "alice"}).allowed


def test_what_the_packages_grant_still_works_on_a_fresh_box(tmp_path, monkeypatch):
    """Removing the broad rule must not cost a user what a package gives them:
    their own rows, the pages the packages make public or registered, and the
    probe records the starter policy opens to signed-in users."""
    box = FreshBox(tmp_path, monkeypatch, "app-billing", "app-notes")
    _enforced(box)
    alice, bob = box.user("alice"), box.user("bob")
    object_records.create_collection_record(
        "wallets", {"id": "w-alice", "owner_id": "alice", "currency": "USD", "kind": "balance"},
        base_dir=box.data, preserve_read_only=True)

    status, body = box.call("/collections/wallets/records", headers=alice)
    assert status == 200 and [r["id"] for r in body["records"]] == ["w-alice"]
    status, _ = box.call("/collections/billing_plans/records", headers=bob)
    assert status == 200                                    # a registered read the package ships

    status, body = box.call("/collections/notes/records", method="POST",
                            payload={"id": "n1", "title": "mine", "content": "x", "owner_id": "alice"}, headers=alice)
    assert status in (200, 201), (status, body)
    status, body = box.call("/collections/notes/records", headers=alice)
    assert status == 200 and [r["id"] for r in body["records"]] == ["n1"]
    status, body = box.call("/collections/notes/records", headers=bob)
    assert status == 200 and body["records"] == []

    status, _ = box.call("/objects/site_home", headers=())
    assert status != 403                                    # public home page, starter rule
    status, body = box.call("/collections/dbbasic_probe/records", method="POST",
                            payload={"id": "p1"}, headers=alice)
    assert status in (200, 201, 400), (status, body)        # allowed through; 400 would be a schema verdict
    assert status != 403
