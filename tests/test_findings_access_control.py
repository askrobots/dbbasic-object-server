"""Access-control findings from the pages / hooks-actions inventory, reproduced
end to end.

Each test drives the REAL ASGI app in process, with permission enforcement ON,
the owning package(s) really installed into tmp_path, and real sessions for
non-admin users (object_identity.create_user / create_session). Nothing here
fixes anything: every test asserts the CORRECT, secure behaviour.

  * A finding that is real is `xfail(strict=True)`: green today, and it fails
    loudly (XPASS) the day somebody fixes it, which is the cue to delete the
    marker. Every xfail below was seen to fail for the reason in its `reason`.
  * A finding that is refuted is a normal passing test that pins the correct
    behaviour.

Why a test cannot "fail" for an unrelated reason: set-up and control checks
(the owner CAN see the thing, the API DOES refuse the other user, the route
IS enabled, enforcement IS effective) raise `SetupBroken`, which is not an
AssertionError. The xfails are declared `raises=AssertionError`, so a broken
fixture, a missing dependency or a 404 from a route that is not enabled shows
up as a real failure instead of being swallowed as "expected".

Write-ups with file:line: config-inventory/pages.md, config-inventory/hooks-actions.md
(the inventory's own checkout path is /Users/dan/code/softwaredistros/config-inventory).
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections import namedtuple
from datetime import datetime, timezone
from pathlib import Path

import pytest

import object_identity
import object_packages
import object_permission_store
import object_records
import object_server

ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = ROOT / "packages"
ADMIN_TOKEN = "unit-test-only-admin-token"
JSON_HEADERS = [("content-type", "application/json")]

Response = namedtuple("Response", "status headers body")


class SetupBroken(Exception):
    """A precondition of the scenario failed. Deliberately NOT an
    AssertionError, so an xfail(raises=AssertionError) cannot swallow it."""


def precondition(condition, message):
    if not condition:
        raise SetupBroken(message)


def finding(summary, doc):
    return pytest.mark.xfail(
        strict=True, raises=AssertionError,
        reason=f"FINDING: {summary}, see config-inventory/{doc}")


def _text(response):
    return response.body.decode("utf-8", "replace")


def _json(response):
    return json.loads(response.body.decode("utf-8"))


def _page_text(response):
    """HTML with the <style> blocks removed, so assertions read page content."""
    return re.sub(r"<style.*?</style>", "", _text(response), flags=re.S)


def _package_closure(names):
    """Packages in dependency order (install_package does not resolve them)."""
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


class Site:
    """A permissioned install: real packages, enforcement ON, real sessions."""

    def __init__(self, tmp_path, monkeypatch, packages, *, env=None):
        self.data = tmp_path / "data"
        self.root = tmp_path / "objects"
        self.root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        monkeypatch.setenv("DBBASIC_ENABLE_SITE_ROUTES", "true")
        monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
        # In-process execution (no per-call subprocess/pool) and a full scan.
        for name in ("DBBASIC_OBJECT_TIMEOUT_SECONDS", "DBBASIC_WORKER_POOL_SIZE",
                     "DBBASIC_ROW_FILTER_INDEX", "DBBASIC_TRUSTED_IN_PROCESS_OBJECTS",
                     "DBBASIC_ALLOW_UNREADY_PERMISSION_ENFORCEMENT",
                     "DBBASIC_ENABLE_SESSION_ADMIN_GATES"):
            monkeypatch.delenv(name, raising=False)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        self.installed = _package_closure(packages)
        for package in self.installed:
            object_packages.install_package(
                package, root=PACKAGES_ROOT, base_dir=self.data, object_roots=[self.root])
        self.admin = [("authorization", f"Token {ADMIN_TOKEN}")]

    def require_enforcement(self):
        status = self.call("/permissions/status", headers=self.admin)
        precondition(status.status == 200, f"/permissions/status: {status.status}")
        flags = _json(status)["permissions"]
        precondition(flags["enforcement_enabled"] and not flags["enforcement_blocked"],
                     f"permission enforcement is not effective: {flags}")

    def user(self, user_id, roles=()):
        """A registered user with a real session; returns its headers."""
        object_identity.create_user(
            {"user_id": user_id, "roles": list(roles)}, base_dir=self.data)
        session = object_identity.create_session({"user_id": user_id}, base_dir=self.data)
        return [("authorization", f"Bearer {session['token']}")]

    def create(self, collection, record):
        """A trusted write (what an action or the daemon does), read-only
        fields allowed so ids, tokens and stamps can be set."""
        return object_records.create_collection_record(
            collection, record, base_dir=self.data, preserve_read_only=True)

    def rows(self, collection):
        return object_records.read_collection_records(collection, base_dir=self.data)

    def row(self, collection, record_id):
        return object_records.get_collection_record(
            collection, record_id, base_dir=self.data)

    def call(self, path, method="GET", payload=None, headers=(), html=False, query=""):
        body = b""
        scope_headers = [(b"accept", (b"text/html" if html else b"application/json"))]
        for name, value in headers:
            scope_headers.append((name.encode("latin-1"), value.encode("latin-1")))
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            scope_headers.append((b"content-type", b"application/json"))
        return asyncio.run(self._asgi(path, method, body, scope_headers, query))

    async def _asgi(self, path, method, body, scope_headers, query):
        messages = []

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "method": method, "path": path,
                 "query_string": query.encode("utf-8"), "headers": scope_headers,
                 "client": ("127.0.0.1", 12345)}
        await object_server.app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        payload = b"".join(m.get("body", b"") for m in messages
                           if m["type"] == "http.response.body")
        headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
        return Response(start["status"], headers, payload)

    def execute(self, object_id, payload, headers):
        return self.call(f"/objects/{object_id}", method="POST", payload=payload,
                         headers=headers)


@pytest.fixture
def make_site(tmp_path, monkeypatch):
    def build(*packages, env=None):
        site = Site(tmp_path, monkeypatch, packages, env=env)
        # Enforcement only becomes effective once a non-admin identity path
        # exists (docs/permissions-model.md), i.e. once a session does.
        site.user("probe-user")
        site.require_enforcement()
        return site
    return build


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# =============================================================================
# 1. Stale grants: execute rules for objects no manifest ships
# =============================================================================

def stale_execute_grants():
    """(package, object_id, principal) for every execute rule whose object_id is
    not in the SAME package's manifest. Computed from the shipped files, so the
    list is exact rather than remembered."""
    shipped_anywhere = set()
    manifests = {}
    for manifest_path in sorted(PACKAGES_ROOT.glob("*/dbbasic-package.json")):
        manifest = json.loads(manifest_path.read_text())
        manifests[manifest["id"]] = manifest
        shipped_anywhere.update(o["id"] for o in manifest.get("objects", []))
    stale = []
    for package_id, manifest in sorted(manifests.items()):
        rules_path = PACKAGES_ROOT / package_id / "permissions" / "rules.json"
        if not rules_path.exists():
            continue
        mine = {o["id"] for o in manifest.get("objects", [])}
        for rule in json.loads(rules_path.read_text())["rules"]:
            object_id = rule.get("object_id")
            if (rule.get("effect") == "allow" and object_id
                    and "execute" in rule.get("actions", []) and object_id not in mine):
                precondition(object_id not in shipped_anywhere,
                             f"{object_id} is shipped by another package, not stale")
                stale.append((package_id, object_id, rule["principal"]))
    return stale


# The exact set today (14: thirteen `public` page grants plus app-kitchen's).
# Hard-coded so the end-to-end cases below are explicit; the static test
# asserts the live list is empty, and a drift in either direction is visible.
KNOWN_STALE = [
    ("app-articles", "site_articles", "public"),
    ("app-catalog", "site_products", "public"),
    ("app-catalog", "site_locations", "public"),
    ("app-contacts", "site_contacts", "public"),
    ("app-finance", "site_accounts", "public"),
    ("app-finance", "site_journals", "public"),
    ("app-invoices", "site_invoices", "public"),
    ("app-kitchen", "system_kitchen_attention", "registered"),
    ("app-links", "site_links", "public"),
    ("app-notes", "site_notes", "public"),
    ("app-orders", "site_orders", "public"),
    ("app-projects", "site_projects", "public"),
    ("app-tasks", "site_tasks", "public"),
    ("app-templates", "site_templates", "public"),
]


@finding("14 execute grants (13 public, 1 registered) name objects no manifest ships",
         "pages.md section 5 finding 1")
def test_no_package_grants_execute_on_an_object_it_does_not_ship():
    stale = stale_execute_grants()
    assert stale == [], (
        f"{len(stale)} stale execute grants: " + ", ".join(
            f"{pkg}:{oid}({who})" for pkg, oid, who in stale))


def test_the_stale_grant_list_is_what_this_file_thinks_it_is():
    """Control for the e2e cases: KNOWN_STALE must not be a stale memory. If a
    grant is removed (the fix) this fails and the xfails below should go."""
    assert stale_execute_grants() == KNOWN_STALE


def _object_path(root, object_id):
    kind, _, name = object_id.partition("_")
    return root / kind / f"{name}.py"


SECRET_OBJECT = ('def GET(request):\n'
                 '    return {"secret": "created-later-by-an-operator"}\n')


@pytest.mark.parametrize("package_id,object_id,principal", [
    pytest.param(*row, id=row[1], marks=finding(
        f"a later object named {row[1]} is executable by {row[2]} with no rule written for it",
        "pages.md section 5 finding 1"))
    for row in KNOWN_STALE])
def test_an_object_created_later_with_a_stale_id_is_not_executable_without_a_grant(
        make_site, package_id, object_id, principal):
    site = make_site(package_id)
    alice = site.user("alice")
    _object_path(site.root, object_id).parent.mkdir(parents=True, exist_ok=True)
    _object_path(site.root, object_id).write_text(SECRET_OBJECT)

    # Control: the default-deny works for a brand-new id (so a 200 below is
    # the stale grant and nothing else).
    control_id = "site_brand_new_page"
    _object_path(site.root, control_id).write_text(SECRET_OBJECT)
    for who in ([], alice):
        denied = site.call(f"/objects/{control_id}", headers=who)
        precondition(denied.status == 403, f"default-deny control: {denied.status}")
    # Control: the admin can run the object, so a 403 is a permission verdict.
    precondition(site.call(f"/objects/{object_id}", headers=site.admin).status == 200,
                 "the object itself does not run")

    caller = [] if principal == "public" else alice
    response = site.call(f"/objects/{object_id}", headers=caller)
    assert response.status == 403 and "created-later" not in _text(response), (
        f"{principal} caller got {response.status}: {_text(response)[:120]}")


# =============================================================================
# 2. Pages that read storage directly and are the only access gate
# =============================================================================

def _seed_orders(site):
    """alice owns a sale order (with a vendor-side purchase order linked as a
    drop-ship pair) and a standalone purchase order. bob owns nothing."""
    site.create("orders", {
        "id": "so-1", "doc_type": "sale", "number": "SO-ALICE-1",
        "customer_name": "Carol Customer", "status": "confirmed",
        "customer_note": "ALICE-PRIVATE-NOTE", "linked_order_id": "po-1",
        "owner_id": "alice"})
    site.create("orders", {
        "id": "po-1", "doc_type": "purchase", "number": "PO-ALICE-1",
        "customer_name": "Alice Secret Supplier", "status": "confirmed",
        "linked_order_id": "so-1", "owner_id": "alice"})
    site.create("order_lines", {
        "id": "ol-1", "order_id": "so-1", "description": "Alice widget",
        "quantity": "2", "unit_price_cents": "1000", "line_total_cents": "2000",
        "owner_id": "alice"})
    site.create("order_lines", {
        "id": "ol-2", "order_id": "po-1", "description": "Alice vendor pallet",
        "quantity": "2", "unit_price_cents": "400", "line_total_cents": "800",
        "owner_id": "alice"})


def _api_refuses_other_users_order(site, bob, order_id):
    """Control: the collection's own rules refuse bob what the page shows him."""
    direct = site.call(f"/collections/orders/records/{order_id}", headers=bob)
    precondition(direct.status == 403, f"API order read by bob: {direct.status}")
    listing = site.call("/collections/orders/records", headers=bob)
    precondition(listing.status == 200 and _json(listing)["records"] == [],
                 f"bob's order list is not empty: {_text(listing)[:200]}")


@finding("site_kitchen_ticket prints any order's ticket for any signed-in user (no owner check)",
         "pages.md app-kitchen / kitchen_ticket")
def test_kitchen_ticket_refuses_another_users_order(make_site):
    site = make_site("app-kitchen")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_orders(site)
    _api_refuses_other_users_order(site, bob, "so-1")
    own = site.call("/kitchen/so-1/ticket", headers=alice, html=True)
    precondition(own.status == 200 and "ALICE-PRIVATE-NOTE" in _text(own),
                 f"owner cannot open her own ticket: {own.status}")
    precondition(site.call("/kitchen/so-1/ticket", html=True).status == 403,
                 "anonymous visitors should already be refused by the execute rule")

    theirs = site.call("/kitchen/so-1/ticket", headers=bob, html=True)
    text = _page_text(theirs)
    assert not any(secret in text for secret in
                   ("ALICE-PRIVATE-NOTE", "Carol Customer", "Alice widget")), (
        f"bob got HTTP {theirs.status} with alice's customer, note and lines")


@finding("site_dropship_margin shows any order's revenue/cost/margin to any signed-in user (no owner check)",
         "pages.md app-orders / dropship_margin")
def test_dropship_margin_refuses_another_users_order(make_site):
    site = make_site("app-orders")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_orders(site)
    _api_refuses_other_users_order(site, bob, "so-1")
    own = site.call("/orders/so-1/margin", headers=alice, html=True)
    precondition(own.status == 200 and "20.00 USD" in _text(own) and "8.00 USD" in _text(own),
                 f"owner cannot read her own margin page: {own.status} {_page_text(own)[-300:]}")
    precondition(site.call("/orders/so-1/margin", html=True).status == 403,
                 "anonymous visitors should already be refused by the execute rule")

    theirs = site.call("/orders/so-1/margin", headers=bob, html=True)
    text = _page_text(theirs)
    assert not any(secret in text for secret in
                   ("20.00 USD", "8.00 USD", "12.00 USD", "Alice Secret Supplier")), (
        f"bob got HTTP {theirs.status}: revenue 20.00, cost 8.00, margin 12.00 (60%) of alice's order")


@finding("site_receiving_sheet opens any purchase order by id for any signed-in user (checks only user_id)",
         "pages.md app-receiving / receiving_sheet")
def test_receiving_sheet_refuses_another_users_purchase_order(make_site):
    site = make_site("app-receiving")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_orders(site)
    _api_refuses_other_users_order(site, bob, "po-1")
    own = site.call("/purchase-orders/po-1/receive", headers=alice, html=True)
    precondition(own.status == 200 and "Alice Secret Supplier" in _text(own),
                 f"owner cannot open her own receiving sheet: {own.status}")
    precondition(site.call("/purchase-orders/po-1/receive", html=True).status == 403,
                 "anonymous visitors should already be refused by the execute rule")

    theirs = site.call("/purchase-orders/po-1/receive", headers=bob, html=True)
    text = _page_text(theirs)
    assert not any(secret in text for secret in
                   ("Alice Secret Supplier", "Alice vendor pallet", "PO-ALICE-1")), (
        f"bob got HTTP {theirs.status} with alice's supplier, PO number and lines")


def _seed_shipped_order(site):
    site.create("orders", {
        "id": "so-5", "doc_type": "sale", "number": "SO-ALICE-5",
        "customer_name": "Carol Customer", "customer_email": "carol@example.test",
        "status": "shipped", "portal_token": "tok-alice-5", "owner_id": "alice"})
    site.create("order_lines", {
        "id": "sl-1", "order_id": "so-5", "description": "Alice widget",
        "quantity": "2", "unit_price_cents": "1000", "line_total_cents": "2000",
        "owner_id": "alice"})
    site.create("shipments", {
        "id": "sh-1", "order_id": "so-5", "direction": "outbound", "status": "delivered",
        "owner_id": "alice"})
    site.create("shipment_lines", {
        "id": "shl-1", "shipment_id": "sh-1", "order_line_id": "sl-1", "quantity": "2",
        "owner_id": "alice"})


@finding("site_return_form (public execute; any signed-in user is a credential) opens any order's return form by id",
         "pages.md app-returns / return_form")
def test_return_form_refuses_another_users_order(make_site):
    site = make_site("app-returns")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_shipped_order(site)
    _api_refuses_other_users_order(site, bob, "so-5")
    own = site.call("/returns/so-5", headers=alice, html=True)
    precondition(own.status == 200 and "Carol Customer" in _text(own),
                 f"owner cannot open her own return form: {own.status}")
    # Control: the anonymous door is closed without the token (page says so, 200).
    anonymous = site.call("/returns/so-5", html=True)
    precondition("Carol Customer" not in _text(anonymous), "anonymous sees the order")

    theirs = site.call("/returns/so-5", headers=bob, html=True)
    text = _page_text(theirs)
    assert not any(secret in text for secret in
                   ("Carol Customer", "SO-ALICE-5", "Alice widget")), (
        f"bob got HTTP {theirs.status} with alice's customer name, order number and lines")


@finding("action_authorize_return (reached through the return form POST) raises an RMA against any order for any signed-in user",
         "pages.md app-returns / return_form + hooks-actions.md authorize_return")
def test_a_signed_in_stranger_cannot_authorize_a_return_on_someone_elses_order(make_site):
    site = make_site("app-returns")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_shipped_order(site)
    before = len(site.rows("shipments"))
    response = site.call("/returns/so-5", method="POST", headers=bob, html=True,
                         payload={"reason": "other", "qty_sl-1": "1"})
    precondition(response.status in (200, 403, 404, 409), f"unexpected {response.status}")
    inbound = [s for s in site.rows("shipments")
               if s["order_id"] == "so-5" and s["direction"] == "inbound"]
    assert response.status in (403, 404) and not inbound and len(site.rows("shipments")) == before, (
        f"bob's POST got {response.status} and created {len(inbound)} inbound return shipment(s) on alice's order")


def _seed_page_views(site):
    stamp = _now()
    for i in range(3):
        site.create("page_views", {
            "host": "shop.example", "path": "/landing-secret-campaign", "method": "GET",
            "status": "200", "ip": f"203.0.113.{i}", "user_agent": "Mozilla/5.0",
            "session_id": f"sess-{i}", "created_at": stamp})


@finding("site_visitors (registered execute) renders page_views/conversions, which are admin-read-only collections",
         "pages.md app-analytics / visitors")
def test_visitors_page_does_not_show_admin_only_analytics_to_a_registered_user(make_site):
    site = make_site("app-analytics", env={"DBBASIC_ANALYTICS": "on"})
    bob = site.user("bob")
    _seed_page_views(site)
    # Controls: the collection itself is admin-only; the admin sees the data on the page.
    precondition(site.call("/collections/page_views/records", headers=bob).status == 403,
                 "page_views should be admin-read-only through the API")
    precondition(site.call("/collections/page_views/records").status == 403, "anonymous page_views")
    admin_page = site.call("/visitors", headers=site.admin, html=True)
    precondition(admin_page.status == 200 and "/landing-secret-campaign" in _text(admin_page),
                 f"admin cannot see the analytics page: {admin_page.status}")
    precondition(site.call("/visitors", html=True).status == 403, "anonymous /visitors")

    theirs = site.call("/visitors", headers=bob, html=True)
    text = _page_text(theirs)
    assert "/landing-secret-campaign" not in text and "unique visitors" not in text, (
        f"bob got HTTP {theirs.status}: {re.findall(r'<div class=.n.>(\\d+)</div><div class=.k.>([^<]*)', text)}")


def _seed_agent(site):
    site.create("agent_registry", {
        "agent_id": "agent-x", "label": "Agent X", "status": "active",
        "heartbeat_at": _now(), "spend_cap_minor": "1000", "capabilities": "compute",
        "owner_id": "alice"})
    site.create("wallets", {"id": "w-agent", "owner_id": "agent-x", "kind": "balance"})
    site.create("wallet_entries", {
        "wallet_id": "w-agent", "amount_minor": "-1500", "kind": "debit",
        "owner_id": "agent-x"})


def test_agent_registry_rows_are_readable_by_registered_users_through_the_api(make_site):
    """Pins the part of the `agents` finding that is BY DESIGN: the registry
    itself is registered-readable, so who the agents are is not a leak."""
    site = make_site("app-agents")
    bob = site.user("bob")
    site.create("agent_registry", {
        "agent_id": "agent-x", "label": "Agent X", "status": "active",
        "heartbeat_at": _now(), "owner_id": "alice"})
    listing = site.call("/collections/agent_registry/records", headers=bob)
    assert listing.status == 200
    assert [r["agent_id"] for r in _json(listing)["records"]] == ["agent-x"]


@finding("site_agents folds wallet_entries (owner-scoped in the API) into every agent's spend/over-cap for any registered user",
         "pages.md app-agents / agents")
def test_agents_board_does_not_expose_ledger_spend_the_api_hides(make_site):
    site = make_site("app-agents", "app-billing")
    bob = site.user("bob")
    _seed_agent(site)
    # Controls: bob cannot read that ledger row through the API (list is row
    # filtered to nothing, direct read refused); anonymous is refused the page.
    ledger = site.call("/collections/wallet_entries/records", headers=bob)
    precondition(ledger.status == 200 and _json(ledger)["records"] == [],
                 f"bob can read wallet_entries: {_text(ledger)[:200]}")
    precondition(site.call("/agents.json").status == 403, "anonymous /agents.json")
    admin = _json(site.call("/agents.json", headers=site.admin))
    precondition(admin["agents"][0]["spend"]["committed_minor"] == 1500,
                 f"the fold does not see the ledger: {admin['agents']}")

    theirs = site.call("/agents.json", headers=bob)
    precondition(theirs.status == 200 and _json(theirs)["agents"],
                 f"bob cannot reach the board at all: {theirs.status}")
    agent = _json(theirs)["agents"][0]
    assert agent["spend"] is None and agent["agent_id"] == "agent-x" and \
        "agent-x" not in _json(theirs)["over_cap"], (
        f"bob sees agent-x spend {agent['spend']} (cap 1000, committed 1500, over) "
        f"derived from wallet_entries he cannot read")


# =============================================================================
# 3. Thread moderation is client-side only
# =============================================================================

def _seed_thread(site):
    for comment_id, body, status in (
            ("c-ok", "a fine comment", "published"),
            ("c-removed", "REMOVED-BY-MODERATOR-BODY", "removed"),
            ("c-flagged", "FLAGGED-SPAM-BODY", "flagged"),
            ("c-pending", "PENDING-BODY", "pending")):
        site.create("thread_comments", {
            "id": comment_id, "parent_collection": "notes", "parent_id": "n1",
            "body": body, "owner_id": "alice", "status": status})


@finding("thread_comments is registered-readable with no row filter: removed/flagged/pending comments come back from the API",
         "pages.md app-thread / thread")
def test_thread_comments_api_does_not_return_moderated_comments_to_other_users(make_site):
    site = make_site("app-thread")
    alice, bob = site.user("alice"), site.user("bob")
    _seed_thread(site)
    precondition(site.call("/collections/thread_comments/records").status == 403,
                 "anonymous thread read should be refused")
    listing = site.call("/collections/thread_comments/records", headers=bob,
                        query="parent_collection=notes&parent_id=n1")
    precondition(listing.status == 200, f"bob cannot list comments: {listing.status}")
    bodies = {r["body"] for r in _json(listing)["records"]}
    precondition("a fine comment" in bodies, "the published comment is missing")

    direct = site.call("/collections/thread_comments/records/c-removed", headers=bob)
    leaked = bodies & {"REMOVED-BY-MODERATOR-BODY", "FLAGGED-SPAM-BODY", "PENDING-BODY"}
    if direct.status == 200:
        leaked.add(_json(direct)["record"]["body"])
    assert not leaked, f"bob (not the author, not a moderator) read: {sorted(leaked)}"


@finding("the widget's moderation filter (c.status / c.owner_id) cannot work: the API hides `status` and `owner_id` from everyone but a moderator, the author included",
         "pages.md app-thread / thread (thread.py:92-95)")
def test_the_widgets_client_side_moderation_filter_has_the_fields_it_filters_on(make_site):
    site = make_site("app-thread")
    alice = site.user("alice")
    _seed_thread(site)
    listing = site.call("/collections/thread_comments/records", headers=alice,
                        query="parent_collection=notes&parent_id=n1")
    precondition(listing.status == 200 and len(_json(listing)["records"]) >= 1,
                 f"alice (the author) cannot list: {listing.status}")
    records = _json(listing)["records"]
    # thread.py:92-95 hides rows where `(c.status || "published") !== "published"`
    # unless `c.owner_id === viewer`. Both must be present for that to mean anything.
    assert all("status" in r and "owner_id" in r for r in records), (
        f"keys the widget actually receives: {sorted(set().union(*[r.keys() for r in records]))}")


def test_profile_comments_enforce_moderation_with_a_row_filter(make_site):
    """REFUTES the 'worker does it wrong' half and is the correct model for
    thread: only approved rows are visible to anyone but their author."""
    site = make_site("app-worker")
    alice, bob = site.user("alice"), site.user("bob")
    site.create("profiles", {"id": "p1", "display_name": "Alice", "owner_id": "alice"})
    for comment_id, content, status in (
            ("pc-ok", "approved", "approved"), ("pc-pending", "PENDING-SECRET", "pending"),
            ("pc-rejected", "REJECTED-SECRET", "rejected")):
        site.create("profile_comments", {
            "id": comment_id, "profile_id": "p1", "content": content,
            "status": status, "owner_id": "alice"})
    for who in ([], bob):
        listing = site.call("/collections/profile_comments/records", headers=who,
                            query="profile_id=p1")
        assert listing.status == 200
        assert [r["id"] for r in _json(listing)["records"]] == ["pc-ok"]
    assert site.call("/collections/profile_comments/records/pc-pending", headers=bob).status == 403
    own = site.call("/collections/profile_comments/records", headers=alice, query="profile_id=p1")
    assert sorted(r["id"] for r in _json(own)["records"]) == ["pc-ok", "pc-pending", "pc-rejected"]


# =============================================================================
# 4. run_template: private templates, every run readable, existence oracle
# =============================================================================

def _template(site, template_id, owner, *, public="false"):
    site.create("templates", {
        "id": template_id, "name": f"{owner} template", "handler": "echo",
        "body": f"BODY-OF-{template_id} {{topic}}",
        "instructions": f"INSTRUCTIONS-OF-{template_id}", "run_cost_cents": "0",
        "is_public": public, "owner_id": owner})


@finding("action_run_template reads any template by id (trusted read, no owner/is_public check) and stamps its body and instructions onto a run the caller can read",
         "hooks-actions.md action_run_template bug 1")
def test_a_user_cannot_run_another_users_private_template(make_site):
    site = make_site("app-runner")
    bob = site.user("bob")
    site.user("alice")
    _template(site, "tpl-private", "alice")
    precondition(site.call("/collections/templates/records/tpl-private", headers=bob).status == 403,
                 "templates collection should refuse bob the private template")
    precondition(site.execute("action_run_template", {"template_id": "tpl-private"}, []).status == 403,
                 "anonymous run")
    own_template = "tpl-bobs"
    _template(site, own_template, "bob")
    ok = site.execute("action_run_template", {"template_id": own_template}, bob)
    precondition(ok.status == 200 and _json(ok)["status"] == "queued",
                 f"bob cannot run his own template: {ok.status} {_text(ok)[:200]}")

    response = site.execute("action_run_template", {"template_id": "tpl-private",
                                                    "form_data": {"topic": "x"}}, bob)
    stamped = [r for r in site.rows("template_runs") if r["template_id"] == "tpl-private"]
    assert response.status in (403, 404) and not stamped, (
        f"bob's run of alice's PRIVATE template: HTTP {response.status}; stamped body "
        f"{[r['rendered_body'] for r in stamped]} and instructions {[r['instructions'] for r in stamped]}")


@finding("template_runs is registered-read with no row_filter: every user reads every run's form_data, rendered_body, instructions, output, error",
         "hooks-actions.md action_run_template bug 1 (second half)")
def test_template_runs_are_only_readable_by_their_owner(make_site):
    site = make_site("app-runner")
    alice, bob = site.user("alice"), site.user("bob")
    _template(site, "tpl-alice", "alice")
    run = site.execute("action_run_template",
                       {"template_id": "tpl-alice", "form_data": {"topic": "ALICE-FORM-VALUE"}}, alice)
    precondition(run.status == 200, f"alice cannot run her own template: {run.status}")
    run_id = _json(run)["run_id"]
    mine = site.call("/collections/template_runs/records", headers=alice)
    precondition([r["id"] for r in _json(mine)["records"]] == [run_id], "owner cannot list her run")
    precondition(site.call("/collections/template_runs/records").status == 403, "anonymous runs")

    theirs = site.call("/collections/template_runs/records", headers=bob)
    direct = site.call(f"/collections/template_runs/records/{run_id}", headers=bob)
    precondition(theirs.status in (200, 403), f"unexpected {theirs.status}")
    visible = [r["id"] for r in (_json(theirs)["records"] if theirs.status == 200 else [])]
    assert run_id not in visible and direct.status in (403, 404), (
        f"bob listed {len(visible)} run(s) of other users; direct GET -> {direct.status} "
        f"{_text(direct)[:160] if direct.status == 200 else ''}")


@finding("action_run_template answers 404 for a missing template but 200 for someone else's private one: a template-existence oracle",
         "hooks-actions.md action_run_template bug 1/2")
def test_run_template_does_not_distinguish_a_private_template_from_a_missing_one(make_site):
    site = make_site("app-runner")
    carol = site.user("carol")
    site.user("alice")
    _template(site, "tpl-private", "alice")
    missing = site.execute("action_run_template", {"template_id": "tpl-does-not-exist"}, carol)
    precondition(missing.status == 404, f"missing template: {missing.status}")
    private = site.execute("action_run_template", {"template_id": "tpl-private"}, carol)
    assert private.status == missing.status, (
        f"carol: missing template -> {missing.status}, alice's private template -> {private.status}")


@finding("action_run_template answers 404 for a missing task but 403 for someone else's: the existence oracle its own comment says it prevents",
         "hooks-actions.md action_run_template bug 2")
def test_run_template_does_not_distinguish_a_foreign_task_from_a_missing_one(make_site):
    site = make_site("app-runner", "app-tasks")
    carol = site.user("carol")
    site.user("alice")
    _template(site, "tpl-carol", "carol")
    site.create("tasks", {"id": "task-alice", "title": "alice task", "owner_id": "alice"})
    missing = site.execute("action_run_template",
                           {"template_id": "tpl-carol", "task_id": "task-nope"}, carol)
    precondition(missing.status == 404, f"missing task: {missing.status} {_text(missing)[:200]}")
    foreign = site.execute("action_run_template",
                           {"template_id": "tpl-carol", "task_id": "task-alice"}, carol)
    assert foreign.status == missing.status, (
        f"carol: missing task -> {missing.status}, alice's task -> {foreign.status}")


# =============================================================================
# 5. resolve_run: no execute rule (owner branch dead) and fail-open ledger read
# =============================================================================

def _needs_review_run(site, run_id, owner="alice", price="500"):
    site.create("templates", {"id": f"t-{run_id}", "name": "T", "body": "b",
                              "handler": "echo", "owner_id": owner}) \
        if not _has(site, "templates", f"t-{run_id}") else None
    if not _has(site, "wallets", "w-alice"):
        site.create("wallets", {"id": "w-alice", "owner_id": owner, "kind": "balance"})
    site.create("template_runs", {
        "id": run_id, "template_id": f"t-{run_id}", "template_name": "T", "handler": "echo",
        "status": "needs_review", "price_cents": price, "wallet_id": "w-alice", "owner_id": owner})


def _has(site, collection, record_id):
    try:
        return site.row(collection, record_id) is not None
    except Exception:
        return False


def _resolve(site, run_id, headers, decision="charge"):
    return site.execute("action_resolve_run", {"run_id": run_id, "decision": decision}, headers)


@finding("action_resolve_run has no execute rule, so its documented owner path is dead: the owner is refused by default-deny before the action runs",
         "hooks-actions.md action_resolve_run bug 1")
def test_the_owner_of_a_needs_review_run_can_resolve_it(make_site):
    site = make_site("app-runner")
    alice = site.user("alice")
    _needs_review_run(site, "run-owner")
    _needs_review_run(site, "run-admin")
    # Control: the action works at all (admin), so a 403 below is a rule verdict.
    done = _resolve(site, "run-admin", site.admin)
    precondition(done.status == 200 and _json(done)["settlement"] == "settled",
                 f"admin resolve failed: {done.status} {_text(done)[:200]}")
    response = _resolve(site, "run-owner", alice)
    assert response.status == 200, (
        f"owner got HTTP {response.status} {_text(response)[:140]} "
        f"(run still {site.row('template_runs', 'run-owner')['status']})")


def test_a_stranger_cannot_resolve_someone_elses_run(make_site):
    """Must stay true after any fix to the previous test."""
    site = make_site("app-runner")
    site.user("alice")
    bob = site.user("bob")
    _needs_review_run(site, "run-1")
    response = _resolve(site, "run-1", bob)
    assert response.status == 403
    assert site.row("template_runs", "run-1")["status"] == "needs_review"
    assert [r for r in site.rows("wallet_entries")] == []


@finding("action_resolve_run turns a wallet_entries read error into an empty ledger, so an already-released hold is released and charged again",
         "hooks-actions.md action_resolve_run (fail open)")
def test_resolve_run_refuses_to_settle_when_it_cannot_read_the_ledger(make_site, monkeypatch):
    site = make_site("app-runner")
    _needs_review_run(site, "run-settled")
    # The crash this guards: money written, status not yet updated.
    site.create("wallet_entries", {
        "wallet_id": "w-alice", "amount_minor": "500", "kind": "release",
        "generated_from": "template_run/run-settled/release", "owner_id": "alice"})
    before = len(site.rows("wallet_entries"))

    # Control: with a readable ledger it recognises the settlement and writes nothing.
    _needs_review_run(site, "run-control")
    site.create("wallet_entries", {
        "wallet_id": "w-alice", "amount_minor": "500", "kind": "release",
        "generated_from": "template_run/run-control/release", "owner_id": "alice"})
    control_before = len(site.rows("wallet_entries"))
    healthy = _resolve(site, "run-control", site.admin)
    precondition(healthy.status == 200 and _json(healthy)["settlement"] == "already settled",
                 f"healthy ledger control: {_text(healthy)[:200]}")
    precondition(len(site.rows("wallet_entries")) == control_before, "control wrote entries")
    before = len(site.rows("wallet_entries"))

    real_read = object_records.read_collection_records

    def flaky_read(collection, *args, **kwargs):
        caller = sys._getframe(1).f_code.co_filename
        if collection == "wallet_entries" and caller.endswith("resolve_run.py"):
            raise OSError("ledger temporarily unreadable")
        return real_read(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "read_collection_records", flaky_read)
    response = _resolve(site, "run-settled", site.admin)
    monkeypatch.setattr(object_records, "read_collection_records", real_read)
    added = site.rows("wallet_entries")[before:]
    assert not added and response.status >= 400, (
        f"HTTP {response.status} {_text(response)[:80]}; wrote {[(e['kind'], e['amount_minor']) for e in added]} "
        f"on top of the existing release")


# =============================================================================
# 6 / 7. resolve_dispute and confirm_scan: no owner check
# =============================================================================

def _dispute(site, dispute_id, owner="alice"):
    site.create("disputes", {"id": dispute_id, "kind": "other", "summary": "a dispute",
                             "status": "open", "owner_id": owner})


@finding("action_resolve_dispute has no owner check and writes status=resolved directly, skipping the schema guard `owner_id == $user_id`",
         "hooks-actions.md action_resolve_dispute (CC1)")
def test_a_stranger_cannot_resolve_someone_elses_dispute(make_site):
    site = make_site("app-disputes")
    alice, bob = site.user("alice"), site.user("bob")
    _dispute(site, "d-1")
    _dispute(site, "d-mine")
    # Controls: the collection rules and the schema guard refuse bob; the owner may resolve.
    precondition(site.call("/collections/disputes/records/d-1", headers=bob).status == 403,
                 "bob can read alice's dispute through the API")
    via_api = site.call("/collections/disputes/records/d-1", method="PUT", headers=bob,
                        payload={"status": "resolved", "resolution_kind": "no_action",
                                 "resolution_note": "x"})
    precondition(via_api.status == 403 and site.row("disputes", "d-1")["status"] == "open",
                 f"the API lets bob resolve: {via_api.status}")
    mine = site.execute("action_resolve_dispute",
                        {"dispute_id": "d-mine", "resolution_kind": "no_action", "note": "mine"}, alice)
    precondition(mine.status == 200 and site.row("disputes", "d-mine")["status"] == "resolved",
                 f"the owner cannot resolve her own dispute: {mine.status} {_text(mine)[:200]}")

    response = site.execute("action_resolve_dispute",
                            {"dispute_id": "d-1", "resolution_kind": "no_action",
                             "note": "bob closes alice's dispute"}, bob)
    after = site.row("disputes", "d-1")
    assert response.status in (403, 404) and after["status"] == "open", (
        f"bob got HTTP {response.status}; alice's dispute is now status={after['status']!r} "
        f"resolved_by={after['resolved_by']!r} note={after['resolution_note']!r}")


def _scan(site, scan_id, owner):
    site.create("scans", {
        "id": scan_id, "filename": f"{scan_id}.jpg", "status": "extracted",
        "extracted": json.dumps({"vendor": f"VENDOR-OF-{scan_id}", "total_cents": 4200,
                                 "date": "2026-11-01"}),
        "ocr_engine": "test", "owner_id": owner})


@finding("action_confirm_scan has no owner check: any signed-in user confirms another user's scan (creating an expense in their books and consuming the scan)",
         "hooks-actions.md action_confirm_scan")
def test_a_stranger_cannot_confirm_someone_elses_scan(make_site):
    site = make_site("app-intake", "app-finance")
    alice, bob = site.user("alice"), site.user("bob")
    _scan(site, "scan-a", "alice")
    precondition(site.call("/collections/scans/records/scan-a", headers=bob).status == 403,
                 "bob can read alice's scan through the API")
    _scan(site, "scan-mine", "alice")
    mine = site.execute("action_confirm_scan", {"scan_id": "scan-mine", "amount_cents": "4200",
                                                "description": "mine"}, alice)
    precondition(mine.status == 200, f"owner cannot confirm: {mine.status} {_text(mine)[:200]}")
    expenses_before = len(site.rows("expenses"))

    response = site.execute("action_confirm_scan", {"scan_id": "scan-a", "amount_cents": "4200",
                                                    "description": "confirmed by bob"}, bob)
    assert response.status in (403, 404) and site.row("scans", "scan-a")["status"] == "extracted" \
        and len(site.rows("expenses")) == expenses_before, (
        f"bob got HTTP {response.status}; scan-a is {site.row('scans', 'scan-a')['status']!r}; "
        f"new expense owners: {[e['owner_id'] for e in site.rows('expenses')[expenses_before:]]}")


@finding("action_confirm_scan preview returns another user's extraction (vendor, date, total) that the scans collection refuses him",
         "hooks-actions.md action_confirm_scan")
def test_confirm_scan_preview_does_not_disclose_another_users_scan(make_site):
    site = make_site("app-intake", "app-finance")
    site.user("alice")
    bob = site.user("bob")
    _scan(site, "scan-a", "alice")
    precondition(site.call("/collections/scans/records/scan-a", headers=bob).status == 403,
                 "bob can read alice's scan through the API")
    response = site.execute("action_confirm_scan",
                            {"scan_id": "scan-a", "preview": True, "amount_cents": "1"}, bob)
    precondition(response.status in (200, 403, 404), f"unexpected {response.status}")
    assert "VENDOR-OF-scan-a" not in _text(response), (
        f"bob's preview of alice's scan: HTTP {response.status} {_text(response)[:260]}")


@finding("action_confirm_scan takes owner_id from the request body before the caller's identity: a user can plant an expense in anyone's books",
         "hooks-actions.md action_confirm_scan (owner_id from payload)")
def test_confirm_scan_ignores_a_caller_supplied_owner_id(make_site):
    site = make_site("app-intake", "app-finance")
    bob = site.user("bob")
    site.user("carol")
    _scan(site, "scan-bob", "bob")
    # Control: with no owner_id the expense is bob's own.
    _scan(site, "scan-bob-2", "bob")
    plain = site.execute("action_confirm_scan", {"scan_id": "scan-bob-2", "amount_cents": "4200",
                                                 "description": "plain"}, bob)
    precondition(plain.status == 200 and
                 [e["owner_id"] for e in site.rows("expenses")] == ["bob"],
                 f"control confirm: {plain.status} {_text(plain)[:200]}")

    response = site.execute("action_confirm_scan",
                            {"scan_id": "scan-bob", "amount_cents": "4200",
                             "description": "planted", "owner_id": "carol"}, bob)
    planted = [e for e in site.rows("expenses") if e["description"] == "planted"]
    assert not planted or planted[0]["owner_id"] == "bob", (
        f"bob (HTTP {response.status}) created an expense owned by {planted[0]['owner_id']!r}")


# =============================================================================
# 8. customer_funds has no execute rule
# =============================================================================

def test_customer_funds_is_not_reachable_by_a_non_admin_session(make_site):
    """REFUTED as an exposure. With no execute rule the default-deny applies:
    anonymous and an ordinary signed-in user are refused by the permission
    layer; only an admin-role session (or the admin token) reaches the page.
    Residual: the page's own 'sign in' / 'admin identity required' messages are
    unreachable for those callers, who get a bare JSON 403 instead."""
    site = make_site("app-billing", "app-settings")
    alice = site.user("alice")
    boss = site.user("boss", roles=["admin"])
    for path in ("/customer-funds", "/objects/site_customer_funds"):
        for who, name in (([], "anonymous"), (alice, "alice")):
            refused = site.call(path, headers=who, html=True)
            assert refused.status == 403, (name, path, refused.status)
            assert "no matching role rule" in _text(refused), _text(refused)[:200]
    served = site.call("/customer-funds", headers=boss, html=True)
    assert served.status == 200
    page = _page_text(served)
    assert "signed in as <strong>boss</strong>" in page and "Not configured" in page, page[-400:]


# =============================================================================
# 9. GET handlers that write
# =============================================================================

def _sent_document(site):
    site.create("sent_documents", {
        "id": "sd-1", "kind": "order", "source": "orders/ord-1", "token": "tok-doc-1",
        "sent_to": "grace@example.test", "sent_at": _now(), "opened_at": "",
        "owner_id": "alice"})
    return "tok-doc-1"


@finding("GET /d/{token} (public) writes sent_documents.opened_at: a state change on a safe method, triggerable by anyone holding the link, a mail scanner or a link prefetcher",
         "pages.md app-documents / document")
def test_opening_a_document_link_with_get_does_not_modify_the_record(make_site):
    site = make_site("app-documents")
    token = _sent_document(site)
    # Control: a wrong token neither renders nor writes.
    nothing = site.call("/d/not-a-token", html=True)
    precondition(nothing.status == 404 and site.row("sent_documents", "sd-1")["opened_at"] == "",
                 f"unknown token control: {nothing.status}")
    rev_before = object_records.compute_record_rev(site.row("sent_documents", "sd-1"))

    response = site.call(f"/d/{token}", html=True)             # anonymous, no credentials
    precondition(response.status in (200, 404), f"unexpected {response.status}")
    row = site.row("sent_documents", "sd-1")
    assert row["opened_at"] == "" and object_records.compute_record_rev(row) == rev_before, (
        f"anonymous GET /d/<token> -> {response.status}; opened_at is now {row['opened_at']!r}")


def _portal_invoice(site):
    site.create("invoices", {
        "id": "inv-1", "doc_type": "invoice", "number": "INV-1", "customer_name": "Grace",
        "status": "sent", "total_cents": "1000", "portal_token": "tok-inv-1",
        "portal_views": "0", "owner_id": "alice"})
    return "tok-inv-1"


@finding("GET /pay/{token} (public) writes invoices.portal_views and last_viewed_at (and bumps the invoice's record rev)",
         "pages.md app-invoices / invoice_portal")
def test_opening_the_invoice_portal_with_get_does_not_modify_the_invoice(make_site):
    site = make_site("app-invoices")
    token = _portal_invoice(site)
    nothing = site.call("/pay/not-a-token", html=True)
    precondition(nothing.status == 404 and site.row("invoices", "inv-1")["portal_views"] == "0",
                 f"unknown token control: {nothing.status}")
    rev_before = object_records.compute_record_rev(site.row("invoices", "inv-1"))

    response = site.call(f"/pay/{token}", html=True)           # anonymous, no credentials
    precondition(response.status == 200 and "INV-1" in _text(response),
                 f"the portal did not render: {response.status}")
    row = site.row("invoices", "inv-1")
    assert row["portal_views"] == "0" and object_records.compute_record_rev(row) == rev_before, (
        f"anonymous GET /pay/<token> -> portal_views={row['portal_views']!r}, "
        f"last_viewed_at={row['last_viewed_at']!r}, record rev changed="
        f"{object_records.compute_record_rev(row) != rev_before}")


# =============================================================================
# 10. A deny rule with a row filter and a non-owner principal
# =============================================================================

def _policy_site(tmp_path, monkeypatch, deny_principal):
    data = tmp_path / "data"
    (data / "schemas").mkdir(parents=True)
    (data / "schemas" / "notes.json").write_text(json.dumps({
        "name": "notes", "fields": [
            {"name": "id"}, {"name": "content"}, {"name": "status"}, {"name": "owner_id"}]}))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(tmp_path / "objects"))
    monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("DBBASIC_ENABLE_PERMISSION_ENFORCEMENT", "true")
    monkeypatch.delenv("DBBASIC_ROW_FILTER_INDEX", raising=False)
    object_permission_store.replace_policy({
        "access_mode": "role_based",
        "rules": [
            {"effect": "deny", "principal": deny_principal, "actions": ["read"],
             "collection": "notes", "row_filter": {"status": "archived"},
             "reason": "archived notes are put away"},
            {"effect": "allow", "principal": "registered", "actions": ["read"],
             "collection": "notes", "reason": "everyone signed in reads notes"}]}, data)
    site = Site.__new__(Site)
    site.data = data
    site.root = tmp_path / "objects"
    site.admin = [("authorization", f"Token {ADMIN_TOKEN}")]
    alice = site.user("alice")
    for record in ({"id": "n1", "content": "open note", "status": "open", "owner_id": "bob"},
                   {"id": "n2", "content": "archived note", "status": "archived", "owner_id": "bob"},
                   {"id": "n3", "content": "alice archived", "status": "archived", "owner_id": "alice"}):
        site.create("notes", record)
    site.require_enforcement()
    return site, alice


@finding("a deny rule with a row_filter and a non-owner principal matches the collection-level check (record=None) and refuses the WHOLE list with 403, while per-record reads filter correctly",
         "hooks-actions.md / permissions engine (see test_row_filter_pushdown_http POLICY comment)")
def test_a_filtered_deny_for_registered_hides_only_the_matching_rows(tmp_path, monkeypatch):
    site, alice = _policy_site(tmp_path, monkeypatch, "registered")
    # Controls: per-record decisions are exactly right, so the policy is sound.
    assert site.call("/collections/notes/records/n1", headers=alice).status == 200
    assert site.call("/collections/notes/records/n2", headers=alice).status == 403
    assert site.call("/collections/notes/records/n3", headers=alice).status == 403
    listing = site.call("/collections/notes/records", headers=alice)
    assert listing.status == 200 and [r["id"] for r in _json(listing)["records"]] == ["n1"], (
        f"list -> HTTP {listing.status} {_text(listing)[:120]}")


def test_a_filtered_deny_for_the_owner_principal_hides_only_the_matching_rows(tmp_path, monkeypatch):
    """The documented-working case, as the contrast: the same deny with
    principal `owner` narrows the list instead of refusing it (alice owns n3
    only, so only n3 goes; n2 is bob's and the owner-deny does not apply)."""
    site, alice = _policy_site(tmp_path, monkeypatch, "owner")
    listing = site.call("/collections/notes/records", headers=alice)
    assert listing.status == 200
    assert [r["id"] for r in _json(listing)["records"]] == ["n1", "n2"]
