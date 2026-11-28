"""Reproductions of suspected bugs in before-write GATES on money and stock.

Source: config-inventory/hooks-actions.md (a read-only inventory: every
entry there came from reading code, none from running it). This file is the
running half. Nothing here is fixed and no existing file was changed.

Convention, the same one tests/test_findings_actions.py and
tests/test_findings_access_control.py use:

  * every test asserts the CORRECT behaviour -- the invariant holds, or the
    write is refused;
  * a finding that is real is ``xfail(strict=True)``, so the suite is green
    today and goes red the day the gate is fixed (delete the marker then);
  * a finding that is refuted is a plain passing test pinning what protects
    the path.

An xfail that can fail for the wrong reason is worse than no test, so the
xfails are declared ``raises=AssertionError`` and every PRECONDITION of a
reproduction (the package installed, the user allowed in, the control write
refused by the gate as it should be) goes through ``must``/``ok``, which
raise ``SetupBroken`` instead. A missing dependency, a permission refusal
before the gate, or a validation error on an unrelated field is therefore a
loud failure, never a quiet xfail. Each xfail below was first run without
its marker and seen to fail on its last assertion with the numbers quoted
in its docstring.

How the paths are driven:

  * HTTP-path findings go through the real ASGI app in process, with the
    real packages installed by ``object_packages.install_package``,
    permission enforcement ON, and a signed-in NON-admin session (``ann``).
    Sessions must send ``owner_id`` on create: the row-filtered rule is
    checked before the server stamps it.
  * app_settings is the one exception: no rule lets a signed-in user write
    it, so its hook is only reachable with the admin token, and that is what
    those tests use (the refusal for ``ann`` is pinned too).
  * storage-level writers (auto top-up, gift-card issue, bank import) are
    run as the real objects through ``object_execution.execute_object``.
  * a race is made deterministic by running the second writer INSIDE a
    patched call of the first, at the exact point between its check and its
    write. For the HTTP races the second request runs on its own thread and
    is joined, so a future fix that holds a lock across check+write makes
    the test pass rather than deadlock.
  * a failing read is simulated for ONE caller only: the patched reader
    raises only when the named collection is read from the named file (the
    gate's own read), so the write path's reads still work.
"""

import contextlib
import json
import pathlib
import sys
import threading
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from conftest import stage_collection

import object_execution
import object_handlers
import object_packages
import object_records
import object_server
import object_stock
import object_stripe
import object_worker_pool
import python_object_runtime
from test_object_server import TEST_ADMIN_TOKEN, request as http_request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
RUNTIME = python_object_runtime.PythonObjectRuntime()
ADMIN = [("authorization", f"Token {TEST_ADMIN_TOKEN}"), ("content-type", "application/json")]
CREATED = (200, 201)


class SetupBroken(Exception):
    """A precondition of a reproduction did not hold. Deliberately NOT an
    AssertionError, so ``xfail(raises=AssertionError)`` cannot swallow it."""


def must(condition, detail):
    if not condition:
        raise SetupBroken(detail)


def ok(result, what):
    """The (status, body) of a write that has to succeed for the scenario."""
    status, body = result
    must(status in CREATED, f"{what}: expected success, got {status} {body}")
    return body.get("record", body)


def refused_by_hook(result, what, *, status):
    """A control: the gate under test really does refuse this, here."""
    got, body = result
    must(got == status and body.get("code") == "hook_rejected",
         f"{what}: expected the hook to refuse with {status}, got {got} {body}")
    return body


@pytest.fixture(autouse=True)
def fresh_handler_index():
    """The handler index is a module global built from the object root in
    force when it was first asked; every site here has its own root."""
    object_handlers.invalidate()
    yield
    object_handlers.invalidate()


# --- the site ------------------------------------------------------------------


class Site:
    def __init__(self, data, root):
        self.data = data
        self.root = root
        self.headers = {}

    def call(self, method, path, who, body=None, query=""):
        headers = ADMIN if who == "admin" else self.headers[who]
        status, _, payload = http_request(
            path, method=method, query_string=query,
            body=json.dumps(body).encode("utf-8") if body is not None else b"",
            headers=list(headers))
        return status, payload

    def post(self, collection, who, record):
        if who != "admin":
            record = {"owner_id": who, **record}
        return self.call("POST", f"/collections/{collection}/records", who, record)

    def put(self, collection, record_id, who, changes):
        return self.call("PUT", f"/collections/{collection}/records/{record_id}", who, changes)

    def delete(self, collection, record_id, who):
        return self.call("DELETE", f"/collections/{collection}/records/{record_id}", who)

    def get(self, collection, record_id):
        return object_records.get_collection_record(collection, record_id, base_dir=self.data)

    def rows(self, collection, **where):
        return [row for row in object_records.read_collection_records(collection, base_dir=self.data)
                if all(row.get(k) == v for k, v in where.items())]

    def exists(self, collection, record_id):
        return any(row["id"] == record_id for row in self.rows(collection))


def build_site(tmp_path, monkeypatch, packages, *, users=("ann",), roles=None, handlers=False):
    """Real packages, enforcement on, one session per user. Objects run in
    process (no timeout, no worker pool) so a narrow monkeypatch reaches the
    hook the server actually runs."""
    data = tmp_path / "data"
    root = tmp_path / "objects"
    root.mkdir()
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(root))
    monkeypatch.setenv(object_server.ADMIN_TOKEN_ENV, TEST_ADMIN_TOKEN)
    monkeypatch.setenv(object_server.PERMISSION_ENFORCEMENT_ENV, "true")
    monkeypatch.setenv(object_server.PERMISSION_UNREADY_ENFORCEMENT_ENV, "true")
    monkeypatch.delenv(object_server.OBJECT_TIMEOUT_SECONDS_ENV, raising=False)
    monkeypatch.delenv(object_worker_pool.WORKER_POOL_SIZE_ENV, raising=False)
    if handlers:
        monkeypatch.setenv(object_handlers.HANDLERS_ENABLED_ENV, "true")
    else:
        monkeypatch.delenv(object_handlers.HANDLERS_ENABLED_ENV, raising=False)
    for name in packages:
        object_packages.install_package(name, root=PACKAGES, base_dir=data, object_roots=[root])
    object_handlers.invalidate()

    site = Site(data, root)
    for user in users:
        status, _, created = http_request(
            "/identity/sessions", method="POST",
            body=json.dumps({"user_id": user, "roles": list((roles or {}).get(user, []))}).encode(),
            headers=list(ADMIN))
        must(status == 201, f"session for {user}: {status} {created}")
        site.headers[user] = [("authorization", f"Bearer {created['token']}"),
                              ("content-type", "application/json")]
    status, identity = site.call("GET", "/identity", users[0])
    must(status == 200 and identity["subject"]["user_id"] == users[0]
         and identity["auth"]["method"] == "session_token"
         and identity["permissions"]["enforcement_enabled"] is True,
         f"not a signed-in non-admin session under enforcement: {identity}")
    return site


@contextlib.contextmanager
def failing_reads(collection, caller_file):
    """Make ONE caller's read of one collection raise, and nothing else.

    Yields the list of function names the failure fired in, so a test can
    insist the simulated failure actually happened inside the gate."""
    real = object_records.read_collection_records
    fired = []

    def read(name, *args, **kwargs):
        frame = sys._getframe(1)
        if name == collection and frame.f_code.co_filename.endswith(caller_file):
            fired.append(frame.f_code.co_name)
            raise OSError(f"simulated: {collection} is unreadable")
        return real(name, *args, **kwargs)

    object_records.read_collection_records = read
    try:
        yield fired
    finally:
        object_records.read_collection_records = real


def overlap_two_creates(monkeypatch, collection, first, second):
    """Request A passes its hook; before A's persist, request B runs start
    to finish; then A persists. Returns (A's result, B's result).

    This is the window AGENTS.md names ("a BEFORE_WRITE hook runs before the
    write lock"). B runs on its own thread and is joined with a timeout, so
    if a fix ever holds a lock across hook+write B simply waits for A."""
    real = object_records.create_collection_record
    state = {"armed": True, "second": None, "thread": None}

    def create(name, record, *args, **kwargs):
        if name == collection and state["armed"]:
            state["armed"] = False
            worker = threading.Thread(target=lambda: state.__setitem__("second", second()))
            state["thread"] = worker
            worker.start()
            worker.join(timeout=20)
        return real(name, record, *args, **kwargs)

    monkeypatch.setattr(object_records, "create_collection_record", create)
    try:
        first_result = first()
        must(state["thread"] is not None, "request A never reached its persist: no overlap happened")
        state["thread"].join(timeout=20)
    finally:
        monkeypatch.setattr(object_records, "create_collection_record", real)
    must(state["second"] is not None, "request B never finished")
    return first_result, state["second"]


def run_object(object_id, payload, package, *, method="POST"):
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(object_id, method=method, payload=payload),
        roots=[PACKAGES / package / "objects"])


# --- every gate under test is wired -------------------------------------------

GATED = [
    ("app-billing", "wallet_entries", "hook_wallet_entries"),
    ("app-billing", "usage_events", "hook_usage_events"),
    ("app-payments", "payments", "hook_payments"),
    ("app-payments", "refunds", "hook_refunds"),
    ("app-catalog", "stock_moves", "hook_stock_moves"),
    ("app-timers", "time_logs", "hook_time_logs"),
    ("app-finance", "fin_journals", "hook_fin_journals"),
    ("app-finance", "fin_journal_lines", "hook_fin_journal_lines"),
    ("app-receiving", "receipt_lines", "hook_receipt_lines"),
    ("app-shipping", "shipment_lines", "hook_shipment_lines"),
    ("app-banking", "bank_lines", "hook_bank_lines"),
    ("app-intake", "scans", "hook_scans"),
    ("app-settings", "app_settings", "hook_app_settings"),
]


@pytest.mark.parametrize("package,collection,hook", GATED)
def test_the_gate_is_declared_by_its_schema(package, collection, hook):
    """AGENTS.md: a hook is wired by the SCHEMA, not by its name. Every
    finding below is about a gate that DOES run on create; this pins that,
    so none of the xfails can be explained away as an unwired hook. (The
    inventory found no such assertion for eleven of these.)"""
    schema = json.loads((PACKAGES / package / "schemas" / f"{collection}.json").read_text())
    assert schema.get("hooks", {}).get("before_write") == hook


# =============================================================================
# 1. hook_wallet_entries does not protect the writers it was written for
# =============================================================================

def wallet_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for package, name in (("app-billing", "wallets"), ("app-billing", "wallet_entries"),
                          ("app-settings", "app_settings"), ("app-catalog", "products"),
                          ("app-orders", "orders"), ("app-orders", "order_lines"),
                          ("app-invoices", "invoices"), ("app-payments", "payments"),
                          ("app-payments", "refunds")):
        stage_collection(data, package, name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    return data


def ledger(data, **where):
    return [row for row in object_records.read_collection_records("wallet_entries", base_dir=data)
            if all(row.get(k) == v for k, v in where.items())]


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: system_wallet_replenish writes wallet_entries at storage level, so "
    "hook_wallet_entries' used-once marker rule never sees it: two overlapping passes "
    "credit 1000 for one 500 card charge, see config-inventory/hooks-actions.md"))
def test_two_overlapping_auto_topups_credit_the_wallet_once(tmp_path, monkeypatch):
    """The exact scenario hook_wallet_entries' docstring gives as the reason
    for its Rule 2 ("two overlapping passes both find no marker and both
    credit the wallet"), run through the REAL replenisher instead of by
    calling the hook by hand as tests/test_wallet.py does.

    Pass A reads the ledger and reaches Stripe; pass B runs start to finish
    while A is waiting on Stripe; A then writes. Stripe sees ONE idempotency
    key and charges the card once (500). Seen today: two auto_topup entries
    carrying the same generated_from, balance_minor 1000 -- the customer has
    500 the shop was never paid."""
    data = wallet_env(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_STRIPE_SECRET_KEY", "sk_test")
    monkeypatch.setenv("DBBASIC_STRIPE_WEBHOOK_SECRET", "whsec_test")
    object_records.create_collection_record("wallets", {
        "id": "w1", "owner_id": "dan", "is_active": "true",
        "auto_replenish_enabled": "true", "auto_replenish_threshold_minor": "1000",
        "auto_replenish_amount_minor": "500", "auto_replenish_monthly_cap_minor": "10000",
        "stripe_customer_id": "cus_1", "payment_method_ref": "pm_1"}, base_dir=data)
    # created_at decides the cap month and no caller can set it: run in the
    # month the records will actually carry (see tests/test_wallet.py).
    today = datetime.now(timezone.utc).strftime("%Y-%m") + "-25"

    charges = {}                       # Stripe's view: one intent per idempotency key
    state = {"nested": False, "inner": None}

    def stripe(config, method, path, params=None, **kwargs):
        key = kwargs.get("idempotency_key")
        intent = charges.setdefault(key, {"id": f"pi_{len(charges) + 1}", "amount": params["amount"]})
        if not state["nested"]:
            state["nested"] = True
            state["inner"] = run_object("system_wallet_replenish", {"today": today}, "app-billing")
        return intent

    monkeypatch.setattr(object_stripe, "api_request", stripe)
    run_object("system_wallet_replenish", {"today": today}, "app-billing")

    inner = state["inner"]
    must(inner is not None and inner.ok and inner.result.get("charged") == 1,
         f"the overlapping pass did not charge: {inner and inner.result}")
    must(len(charges) == 1, f"expected ONE card charge (one idempotency key), got {charges}")
    charged = sum(intent["amount"] for intent in charges.values())
    must(charged == 500, f"card charged {charged}")

    credited = sum(int(row["amount_minor"]) for row in ledger(data, wallet_id="w1"))
    markers = [row["generated_from"] for row in ledger(data, wallet_id="w1")]
    assert credited == charged, (
        f"card charged {charged} once, wallet credited {credited} "
        f"across {len(markers)} entries with markers {markers}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: system_gift_card_issue writes its credit at storage level with a "
    "read-then-write marker check and no hook: two overlapping payment events issue two "
    "5000 cards for one 5000 sale, see config-inventory/hooks-actions.md"))
def test_two_overlapping_payment_events_issue_one_gift_card(tmp_path, monkeypatch):
    """gift_card_issue says "credits are never gated by hook_wallet_entries".
    That stopped being true when the marker rule arrived, and the handler
    HANDLES both payments.record.created and .updated, so two deliveries for
    one payment are ordinary. Delivery B is run at the point delivery A has
    read the ledger (no marker) and is about to open its wallet.

    Seen today: two gift_card wallets, each with a 5000 top-up carrying the
    same marker gift_card/ol1 -- 10000 of spendable credit for one 5000
    sale."""
    data = wallet_env(tmp_path, monkeypatch)
    make = lambda collection, record: object_records.create_collection_record(
        collection, record, base_dir=data)
    make("products", {"id": "gc", "name": "Gift Card $50", "price_cents": "5000",
                      "is_gift_card": "true", "product_type": "digital", "owner_id": "shop"})
    make("invoices", {"id": "inv1", "number": "INV-1", "customer_name": "Ada",
                      "total_cents": "5000", "status": "sent", "owner_id": "shop"})
    make("orders", {"id": "o1", "number": "SO-1", "customer_name": "Ada",
                    "invoice_id": "inv1", "owner_id": "shop"})
    make("order_lines", {"id": "ol1", "order_id": "o1", "product_id": "gc",
                         "description": "Gift Card $50", "quantity": "1",
                         "unit_price_cents": "5000", "line_total_cents": "5000",
                         "owner_id": "shop"})
    payment = make("payments", {"id": "pay1", "invoice_id": "inv1", "amount_cents": "5000",
                                "method": "card", "received_on": "2026-07-24",
                                "status": "received", "owner_id": "shop"})
    event = {"event": "payments.record.created", "collection": "payments",
             "record_id": "pay1", "action": "create", "record": payment}

    real = object_records.create_collection_record
    state = {"nested": False, "inner": None}

    def create(collection, record, *args, **kwargs):
        if collection == "wallets" and not state["nested"]:
            state["nested"] = True
            state["inner"] = run_object("system_gift_card_issue", dict(event),
                                        "app-billing", method="EVENT")
        return real(collection, record, *args, **kwargs)

    monkeypatch.setattr(object_records, "create_collection_record", create)
    run_object("system_gift_card_issue", dict(event), "app-billing", method="EVENT")
    monkeypatch.setattr(object_records, "create_collection_record", real)

    inner = state["inner"]
    must(inner is not None and inner.ok and inner.result.get("issued") == 1,
         f"the overlapping delivery issued nothing: {inner and inner.result}")

    issued = ledger(data, generated_from="gift_card/ol1")
    credit = sum(int(row["amount_minor"]) for row in issued)
    assert credit == 5000, (
        f"one 5000 gift card was sold; {len(issued)} top-ups totalling {credit} "
        f"carry the marker gift_card/ol1")


def test_a_signed_in_user_cannot_write_the_wallet_ledger_and_the_marker_gate_holds_over_http(
        tmp_path, monkeypatch):
    """REFUTES the HTTP half of finding 1, and is the control for the two
    tests above: over HTTP the ledger is closed to a signed-in user by the
    permission rule (read only), and for the one principal that can write
    it there -- the admin token -- the used-once marker rule does run and
    does refuse. The gate works; the storage-level writers just never ask
    it.

    Overdraft through the two named writers is refuted by construction, not
    by a test: both write strictly positive amounts (wallet_replenish.py
    skips amount <= 0, gift_card_issue.py skips line totals <= 0)."""
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-finance",
                       "app-invoices", "app-payments", "app-billing"])
    object_records.create_collection_record(
        "wallets", {"id": "w1", "owner_id": "ann", "is_active": "true"}, base_dir=site.data)

    status, body = site.post("wallet_entries", "ann", {
        "id": "e-self", "wallet_id": "w1", "amount_minor": "999999", "kind": "topup"})
    assert status == 403 and body.get("code") == "forbidden", (status, body)
    assert site.rows("wallet_entries") == []

    credit = {"wallet_id": "w1", "amount_minor": "500", "kind": "auto_topup",
              "generated_from": "auto_topup/w1/2026-07/500", "owner_id": "ann"}
    ok(site.post("wallet_entries", "admin", {"id": "e1", **credit}), "first credit")
    status, body = site.post("wallet_entries", "admin", {"id": "e2", **credit})
    assert status == 409 and body.get("code") == "hook_rejected", (status, body)
    assert "already been posted" in body["error"]

    status, body = site.post("wallet_entries", "admin", {
        "id": "e3", "wallet_id": "w1", "amount_minor": "-501", "kind": "debit", "owner_id": "ann"})
    assert status == 402 and "Insufficient wallet balance" in body["error"], (status, body)
    assert [row["id"] for row in site.rows("wallet_entries")] == ["e1"]


# =============================================================================
# 2. gates run on CREATE only, but the owner may UPDATE and DELETE
# =============================================================================

def payments_site(tmp_path, monkeypatch):
    """One invoice whose only line is 10000, total stamped by the real
    invoice_totals handler (handlers on, as any box taking payments runs)."""
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-invoices", "app-payments"],
                      handlers=True)
    ok(site.post("invoices", "ann", {"id": "inv1", "number": "INV-1", "customer_name": "Acme"}),
       "invoice")
    ok(site.post("invoice_lines", "ann", {"id": "l1", "invoice_id": "inv1", "description": "work",
                                          "quantity": "1", "unit_price_cents": "10000"}), "line")
    must(site.get("invoices", "inv1")["total_cents"] == "10000",
         f"invoice_totals did not stamp the total: {site.get('invoices', 'inv1')}")
    return site


def pay(site, payment_id, amount, invoice_id="inv1"):
    return site.post("payments", "ann", {"id": payment_id, "invoice_id": invoice_id,
                                         "amount_cents": str(amount), "received_on": "2026-07-24"})


def refund(site, refund_id, payment_id, amount):
    return site.post("refunds", "ann", {"id": refund_id, "payment_id": payment_id,
                                        "amount_cents": str(amount), "refunded_on": "2026-07-25"})


def net_received(site, invoice_id="inv1"):
    received = sum(int(row["amount_cents"]) for row in site.rows("payments", invoice_id=invoice_id)
                   if (row.get("status") or "received") == "received")
    refunded = sum(int(row["amount_cents"]) for row in site.rows("refunds", invoice_id=invoice_id))
    return received - refunded


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_payments gates create only and the owner may update: raising "
    "amount_cents 9000 -> 50000 on a 10000 invoice is accepted, see "
    "config-inventory/hooks-actions.md"))
def test_a_payment_cannot_be_raised_past_the_invoice_total_after_it_is_recorded(tmp_path, monkeypatch):
    """ann records 9000 against a 10000 invoice. A second payment of 2000 is
    refused by the overpayment gate (409, "remaining balance of 1000") --
    the control. She then PUTs amount_cents=50000 on the first payment.

    Seen today: 200; payments_received_cents 50000 on a total of 10000,
    balance_due_cents -40000."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 9000), "first payment")
    refused_by_hook(pay(site, "p2", 2000), "overpayment on create", status=409)

    status, _ = site.put("payments", "p1", "ann", {"amount_cents": "50000"})

    invoice = site.get("invoices", "inv1")
    assert net_received(site) <= 10000, (
        f"PUT answered {status}: {net_received(site)} cents now recorded against a "
        f"10000 invoice (balance_due_cents {invoice['balance_due_cents']})")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_refunds gates create only and the owner may update: a 4000 refund "
    "can be raised to 25000 on a 10000 payment, see config-inventory/hooks-actions.md"))
def test_a_refund_cannot_be_raised_past_its_payment_after_it_is_recorded(tmp_path, monkeypatch):
    """Payment 10000, refund 4000. A further refund of 7000 is refused (409,
    "exceeds the refundable 6000") -- the control. ann then PUTs
    amount_cents=25000 on the existing refund.

    Seen today: 200; payments.refunded_cents 25000 on a 10000 payment and the
    invoice's amount_paid_cents -15000."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")
    refused_by_hook(refund(site, "r2", "p1", 7000), "over-refund on create", status=409)

    status, _ = site.put("refunds", "r1", "ann", {"amount_cents": "25000"})

    refunded = sum(int(row["amount_cents"]) for row in site.rows("refunds", payment_id="p1"))
    assert refunded <= 10000, (
        f"PUT answered {status}: {refunded} cents refunded against a 10000 payment "
        f"(invoice amount_paid_cents {site.get('invoices', 'inv1')['amount_paid_cents']})")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: a payment's amount is editable by its owner after refunds exist: 10000 "
    "paid and refunded in full, then the payment lowered to 100, see "
    "config-inventory/hooks-actions.md"))
def test_a_payment_cannot_be_lowered_below_what_was_already_refunded(tmp_path, monkeypatch):
    """The same invariant broken from the other side, so fixing hook_refunds
    alone would not close it. Payment 10000, refunded in full, then the
    payment's amount_cents is PUT to 100.

    Seen today: 200; a 100 payment carrying refunded_cents 10000, invoice
    amount_paid_cents -9900 and balance_due_cents 19900 on a 10000 invoice."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 10000), "refund")

    status, _ = site.put("payments", "p1", "ann", {"amount_cents": "100"})

    paid = int(site.get("payments", "p1")["amount_cents"])
    refunded = sum(int(row["amount_cents"]) for row in site.rows("refunds", payment_id="p1"))
    assert refunded <= paid, (
        f"PUT answered {status}: {refunded} refunded against a payment now worth {paid} "
        f"(invoice balance_due_cents {site.get('invoices', 'inv1')['balance_due_cents']})")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_refunds' positive-amount gate is create only: a 100 refund can be "
    "edited to -999999, which the invoice rollup reads as 999999 MORE paid, see "
    "config-inventory/hooks-actions.md"))
def test_a_refund_cannot_be_edited_to_a_negative_amount(tmp_path, monkeypatch):
    """A refund of -5 is refused on create (400, "must be a positive number
    of cents") -- the control. ann refunds 100 of a 10000 payment, then PUTs
    amount_cents=-999999 on that refund.

    Seen today: 200; the invoice reads refunded_cents -999999 and
    amount_paid_cents 1009999 on 10000 actually received."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    refused_by_hook(refund(site, "r0", "p1", -5), "negative refund on create", status=400)
    ok(refund(site, "r1", "p1", 100), "refund")

    status, _ = site.put("refunds", "r1", "ann", {"amount_cents": "-999999"})

    stored = int(site.get("refunds", "r1")["amount_cents"])
    assert stored > 0, (
        f"PUT answered {status}: refund r1 now reads {stored}; invoice amount_paid_cents "
        f"{site.get('invoices', 'inv1')['amount_paid_cents']} on 10000 received")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_refunds stamps invoice_id from the payment on create only: the owner "
    "can re-point an existing refund at a different invoice, see "
    "config-inventory/hooks-actions.md"))
def test_a_refund_cannot_be_repointed_at_another_invoice(tmp_path, monkeypatch):
    """The hook's own words: invoice_id "always comes from the payment,
    never the client ... the pointer can never disagree with the payment it
    compensates". On create that holds (a client-sent invoice_id is
    overwritten -- the control). ann then PUTs invoice_id=inv2 on a refund
    of a payment against inv1.

    Seen today: 200; the 4000 refund is rolled up on inv2 (which was never
    paid: amount_paid_cents -4000) and no longer on inv1."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Other"}),
       "second invoice")
    ok(pay(site, "p1", 10000), "payment")
    created = ok(site.post("refunds", "ann", {"id": "r1", "payment_id": "p1", "invoice_id": "inv2",
                                              "amount_cents": "4000", "refunded_on": "2026-07-25"}),
                 "refund")
    must(created["invoice_id"] == "inv1", f"the create-time stamp did not hold: {created}")

    status, _ = site.put("refunds", "r1", "ann", {"invoice_id": "inv2"})

    stored = site.get("refunds", "r1")["invoice_id"]
    assert stored == "inv1", (
        f"PUT answered {status}: the refund of payment p1 (invoice inv1) now points at "
        f"{stored}; inv2 amount_paid_cents {site.get('invoices', 'inv2')['amount_paid_cents']}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete refunds: deleting a "
    "full refund reopens its headroom, so 20000 is refunded against a 10000 payment "
    "with 10000 on file, see config-inventory/hooks-actions.md"))
def test_deleting_a_refund_does_not_reopen_its_headroom(tmp_path, monkeypatch):
    """Payment 10000, refunded in full. One more cent is refused (409) -- the
    control. ann DELETEs the refund, then refunds 10000 again.

    Seen today: DELETE 200, second refund 201. Two refunds of 10000 were
    accepted against one 10000 payment and only the second is on file;
    doctrine #3 says money never mutates, it moves."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 10000), "full refund")
    refused_by_hook(refund(site, "r2", "p1", 1), "refund past the payment", status=409)

    deleted, _ = site.delete("refunds", "r1", "ann")
    again, _ = refund(site, "r3", "p1", 10000)

    accepted = 10000 + (10000 if again in CREATED else 0)
    assert accepted <= 10000 and site.exists("refunds", "r1"), (
        f"DELETE answered {deleted}, the second full refund answered {again}: {accepted} "
        f"cents of refunds accepted against a 10000 payment; on file: "
        f"{[(r['id'], r['amount_cents']) for r in site.rows('refunds')]}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete payments: a "
    "refunded payment can be deleted, orphaning its refund and leaving the invoice "
    "paid -4000, see config-inventory/hooks-actions.md"))
def test_a_refunded_payment_cannot_be_deleted_out_from_under_its_refund(tmp_path, monkeypatch):
    """Payment 10000 with a 4000 refund; ann DELETEs the payment.

    Seen today: 200. The refund stays, pointing at a payment that no longer
    exists; the invoice shows payments_received_cents 0, refunded_cents
    4000, amount_paid_cents -4000, balance_due_cents 14000 on a 10000
    invoice."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    status, _ = site.delete("payments", "p1", "ann")

    orphans = [row["id"] for row in site.rows("refunds") if not site.exists("payments", row["payment_id"])]
    invoice = site.get("invoices", "inv1")
    assert orphans == [], (
        f"DELETE answered {status}: refunds {orphans} point at a deleted payment; invoice "
        f"amount_paid_cents {invoice['amount_paid_cents']}, "
        f"balance_due_cents {invoice['balance_due_cents']}")


def stock_site(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-catalog"])
    ok(site.post("products", "ann", {"id": "mug", "name": "Mug", "cost_cents": "500"}), "product")
    ok(site.post("locations", "ann", {"id": "shelf", "name": "Shelf"}), "location")
    return site


def move(site, move_id, **fields):
    return site.post("stock_moves", "ann", {"id": move_id, "product_id": "mug", **fields})


def on_hand(site):
    return object_stock.total_quantity("mug", base_dir=site.data)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_stock_moves gates create only and the owner may update: a purchase "
    "of 10 can be edited to quantity -1000, see config-inventory/hooks-actions.md"))
def test_a_stock_move_cannot_be_edited_to_a_negative_quantity(tmp_path, monkeypatch):
    """Creating a move of -5 is refused (400, "must be positive") -- the
    control. ann creates a purchase of 10 and PUTs quantity=-1000.

    Seen today: 200; the stored move reads -1000 and on-hand for the product
    goes from 10 to -1000 with no compensating move."""
    site = stock_site(tmp_path, monkeypatch)
    refused_by_hook(move(site, "m0", to_location_id="shelf", quantity="-5", reason="purchase"),
                    "negative quantity on create", status=400)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")
    must(on_hand(site) == 10, f"on hand {on_hand(site)}")

    status, _ = site.put("stock_moves", "m1", "ann", {"quantity": "-1000"})

    stored = Decimal(site.get("stock_moves", "m1")["quantity"])
    assert stored > 0, f"PUT answered {status}: move m1 now reads {stored}, on hand {on_hand(site)}"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_stock_moves' loss-shape gate is create only: a waste move can be "
    "edited to have a destination and no source, turning a write-off into a receipt, "
    "see config-inventory/hooks-actions.md"))
def test_a_loss_move_cannot_be_edited_into_a_shelf(tmp_path, monkeypatch):
    """A waste move with a destination is refused on create (400, "cannot
    have a destination") -- the control. ann wastes 1 mug from the shelf,
    then PUTs to_location_id=shelf and clears from_location_id.

    Seen today: 200; on hand goes 10 -> 9 -> 11: the written-off mug and one
    more are back on the shelf, booked as waste."""
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")
    refused_by_hook(move(site, "m0", from_location_id="shelf", to_location_id="shelf",
                         quantity="1", reason="waste"),
                    "waste into a shelf on create", status=400)
    ok(move(site, "m2", from_location_id="shelf", quantity="1", reason="waste"), "waste")
    must(on_hand(site) == 9, f"on hand {on_hand(site)}")

    status, _ = site.put("stock_moves", "m2", "ann",
                         {"to_location_id": "shelf", "from_location_id": ""})

    stored = site.get("stock_moves", "m2")
    assert stored["from_location_id"] == "shelf" and stored["to_location_id"] == "", (
        f"PUT answered {status}: waste move m2 now runs from "
        f"{stored['from_location_id']!r} to {stored['to_location_id']!r}, on hand {on_hand(site)}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete stock_moves: "
    "deleting a purchase move takes on-hand from 10 to 0 with no compensating move, "
    "see config-inventory/hooks-actions.md"))
def test_a_stock_move_cannot_be_deleted(tmp_path, monkeypatch):
    """Stock levels ARE the moves (AGENTS.md), and corrections are new
    compensating moves (the hook's own refusal text). ann DELETEs a purchase
    of 10.

    Seen today: 200; on hand 10 -> 0 and the ledger is empty."""
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", reason="purchase"), "purchase")

    status, _ = site.delete("stock_moves", "m1", "ann")

    assert site.exists("stock_moves", "m1"), (
        f"DELETE answered {status}: the move is gone and on hand is {on_hand(site)}")


def timers_site(tmp_path, monkeypatch):
    """ann logs two billable hours, submits them, and bob (a manager, so not
    the owner) approves at the 12000/hour card: 24000 cents stamped."""
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-projects", "app-tasks", "app-timers"],
                      users=("ann", "bob"), roles={"bob": ["manager"]})
    ok(site.post("rate_cards", "bob", {"id": "rc1", "label": "Standard",
                                       "hourly_rate_cents": "12000", "valid_from": "2026-01-01"}),
       "rate card")
    ok(site.post("time_logs", "ann", {"id": "t1", "started_at": "2026-07-01T09:00:00Z",
                                      "ended_at": "2026-07-01T11:00:00Z",
                                      "duration_seconds": "7200", "billable": "true"}), "time log")
    ok(site.put("time_logs", "t1", "ann", {"status": "submitted"}), "submit")
    approved = ok(site.put("time_logs", "t1", "bob", {"status": "approved"}), "approve")
    must(approved["status"] == "approved" and approved["amount_cents"] == "24000"
         and approved["approved_by"] == "bob", f"not approved as expected: {approved}")
    return site


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete time_logs: an "
    "approved entry worth 24000 can be deleted by the person who logged it, see "
    "config-inventory/hooks-actions.md"))
def test_an_approved_time_log_cannot_be_deleted_by_its_owner(tmp_path, monkeypatch):
    """Editing the approved entry is refused (409, "its record of what
    happened is settled") -- the control. ann then DELETEs it.

    Seen today: 200; the approved, rated 24000-cent entry and bob's approval
    stamp are gone."""
    site = timers_site(tmp_path, monkeypatch)
    refused_by_hook(site.put("time_logs", "t1", "ann", {"duration_seconds": "72000"}),
                    "editing approved time", status=409)

    status, _ = site.delete("time_logs", "t1", "ann")

    assert site.exists("time_logs", "t1"), f"DELETE answered {status}: the approved entry is gone"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete time_logs: a BILLED "
    "entry (24000 already on an invoice) can be deleted, see config-inventory/hooks-actions.md"))
def test_a_billed_time_log_cannot_be_deleted_by_its_owner(tmp_path, monkeypatch):
    """The entry is moved approved -> billed the way the invoice generator
    does it (a storage-level write). Reopening it is refused by the hook
    (409, "Billed time cannot be reopened") -- the control. ann DELETEs it.

    Seen today: 200; the invoice line it produced has no time entry behind
    it."""
    site = timers_site(tmp_path, monkeypatch)
    object_records.update_collection_record("time_logs", "t1", {"status": "billed"},
                                            base_dir=site.data, actor="generate_tm_invoice")
    must(site.get("time_logs", "t1")["status"] == "billed", "not billed")
    refused_by_hook(site.put("time_logs", "t1", "bob", {"status": "rejected"}),
                    "reopening billed time", status=409)

    status, _ = site.delete("time_logs", "t1", "ann")

    assert site.exists("time_logs", "t1"), f"DELETE answered {status}: the billed entry is gone"


def books_site(tmp_path, monkeypatch, *, extra=()):
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-finance", *extra])
    for account, kind in (("cash", "asset"), ("revenue", "income")):
        ok(site.post("fin_accounts", "ann", {"id": account, "name": account, "account_type": kind}),
           account)
    return site


def journal(site, journal_id, date, *, post=True):
    """A balanced 10000/10000 journal, posted through the real transition
    (so hook_fin_journals' balance gate has passed it)."""
    ok(site.post("fin_journals", "ann", {"id": journal_id, "date": date, "description": "sale"}),
       "journal")
    ok(site.post("fin_journal_lines", "ann", {"id": f"{journal_id}-dr", "journal_id": journal_id,
                                              "account_id": "cash", "debit_cents": "10000"}), "debit")
    ok(site.post("fin_journal_lines", "ann", {"id": f"{journal_id}-cr", "journal_id": journal_id,
                                              "account_id": "revenue", "credit_cents": "10000"}),
       "credit")
    if post:
        ok(site.put("fin_journals", journal_id, "ann", {"status": "posted"}), "post")
        must(site.get("fin_journals", journal_id)["status"] == "posted", "not posted")


def totals(site, journal_id):
    lines = site.rows("fin_journal_lines", journal_id=journal_id)
    return (sum(int(line["debit_cents"] or 0) for line in lines),
            sum(int(line["credit_cents"] or 0) for line in lines))


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete fin_journal_lines: "
    "deleting the credit line of a POSTED journal leaves it 10000 debit / 0 credit, see "
    "config-inventory/hooks-actions.md"))
def test_a_line_of_a_posted_journal_cannot_be_deleted(tmp_path, monkeypatch):
    """Seen today: DELETE 200; the posted journal reads debit 10000, credit
    0, still status posted."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    status, _ = site.delete("fin_journal_lines", "j1-cr", "ann")

    debit, credit = totals(site, "j1")
    assert (debit, credit) == (10000, 10000), (
        f"DELETE answered {status}: posted journal j1 is now debit {debit} / credit {credit}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook and the owner may delete fin_journals: a "
    "POSTED journal can be deleted, leaving its two 10000 lines orphaned in the ledger, "
    "see config-inventory/hooks-actions.md"))
def test_a_posted_journal_cannot_be_deleted(tmp_path, monkeypatch):
    """Un-posting is refused by the schema transition (posted has no way
    out) -- the control, and proof the design means posted to be final. ann
    DELETEs the posted journal instead.

    Seen today: 200; the journal is gone and its two lines remain, pointing
    at nothing."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")
    status, body = site.put("fin_journals", "j1", "ann", {"status": "draft"})
    must(status == 400 and "cannot move from 'posted' to 'draft'" in body.get("error", ""),
         f"un-posting was not refused by the transition: {status} {body}")

    status, _ = site.delete("fin_journals", "j1", "ann")

    assert site.exists("fin_journals", "j1"), (
        f"DELETE answered {status}: the posted journal is gone, "
        f"{len(site.rows('fin_journal_lines', journal_id='j1'))} lines still reference it")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_fin_journals freezes nothing once posted: the owner can re-date and "
    "re-describe a POSTED journal in an open period, see config-inventory/hooks-actions.md"))
def test_a_posted_journal_header_cannot_be_edited(tmp_path, monkeypatch):
    """logic-decisions #3: "journals (posted = immutable + reversals)". ann
    PUTs a new date and description on a posted journal; neither date is in
    a closed period.

    Seen today: 200; the posted journal moves from 2026-03-10 to 2026-01-05,
    i.e. into another month's figures."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    status, _ = site.put("fin_journals", "j1", "ann",
                         {"date": "2026-01-05", "description": "something else"})

    stored = site.get("fin_journals", "j1")
    assert (stored["date"], stored["description"]) == ("2026-03-10", "sale"), (
        f"PUT answered {status}: posted journal is now dated {stored['date']} "
        f"and described {stored['description']!r}")


# =============================================================================
# 3. hook_fin_journal_lines never asks whether the parent journal is posted,
#    and reads only the candidate's journal_id
# =============================================================================

@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_fin_journal_lines checks closed periods only, never posted: editing a "
    "line of a POSTED journal makes it debit 1 / credit 10000, see "
    "config-inventory/hooks-actions.md"))
def test_a_line_of_a_posted_journal_cannot_be_edited(tmp_path, monkeypatch):
    """Balance is checked once, on draft -> posted. Afterwards ann PUTs
    debit_cents=1 on the debit line.

    Seen today: 200; the posted journal's rollups read debit_total_cents 1,
    credit_total_cents 10000."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    status, _ = site.put("fin_journal_lines", "j1-dr", "ann", {"debit_cents": "1"})

    debit, credit = totals(site, "j1")
    assert debit == credit == 10000, (
        f"PUT answered {status}: posted journal j1 is now debit {debit} / credit {credit}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_fin_journal_lines checks closed periods only, never posted: a new "
    "line can be added to a POSTED journal, making it debit 10777 / credit 10000, see "
    "config-inventory/hooks-actions.md"))
def test_a_line_cannot_be_added_to_a_posted_journal(tmp_path, monkeypatch):
    """Seen today: 201; the posted journal reads debit 10777, credit 10000."""
    site = books_site(tmp_path, monkeypatch)
    journal(site, "j1", "2026-03-10")

    status, _ = site.post("fin_journal_lines", "ann", {
        "id": "j1-extra", "journal_id": "j1", "account_id": "cash", "debit_cents": "777"})

    debit, credit = totals(site, "j1")
    assert debit == credit == 10000, (
        f"POST answered {status}: posted journal j1 is now debit {debit} / credit {credit}")


def closed_year(site):
    """A posted, balanced journal dated 2025-06-10, an open draft journal in
    2026, and FY2025 closed. Editing a 2025 line in place is refused."""
    journal(site, "j2025", "2025-06-10")
    ok(site.post("fin_journals", "ann", {"id": "j2026", "date": "2026-06-10",
                                         "description": "this year"}), "open journal")
    ok(site.post("fin_closed_periods", "ann", {"id": "fy2025", "start_date": "2025-01-01",
                                               "end_date": "2025-12-31",
                                               "reason": "FY2025 filed"}), "close FY2025")
    refused_by_hook(site.put("fin_journal_lines", "j2025-dr", "ann", {"debit_cents": "1"}),
                    "editing a closed-period line in place", status=409)
    refused_by_hook(site.post("fin_journal_lines", "ann", {
        "id": "late", "journal_id": "j2025", "account_id": "cash", "debit_cents": "5"}),
        "adding a line to a closed-period journal", status=409)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_fin_journal_lines reads only the candidate journal_id: a line can be "
    "MOVED out of a posted journal in a closed period into an open one, leaving FY2025 "
    "at debit 0 / credit 10000, see config-inventory/hooks-actions.md"))
def test_a_line_cannot_be_moved_out_of_a_closed_period_journal(tmp_path, monkeypatch):
    """Editing the 2025 line's amount is refused, adding a 2025 line is
    refused (both 409) -- the controls, inside closed_year. ann instead PUTs
    journal_id=j2026 on the 2025 debit line: the hook looks up the NEW
    parent, finds it in an open period, and passes.

    Seen today: 200; the filed year's journal reads debit 0 / credit 10000
    and the 10000 debit now sits in 2026."""
    site = books_site(tmp_path, monkeypatch)
    closed_year(site)

    status, _ = site.put("fin_journal_lines", "j2025-dr", "ann", {"journal_id": "j2026"})

    debit, credit = totals(site, "j2025")
    assert (debit, credit) == (10000, 10000), (
        f"PUT answered {status}: closed-period journal j2025 is now debit {debit} / "
        f"credit {credit}; j2026 holds {totals(site, 'j2026')}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook: a line of a posted journal inside a CLOSED "
    "period can be deleted by its owner, see config-inventory/hooks-actions.md"))
def test_a_line_of_a_closed_period_journal_cannot_be_deleted(tmp_path, monkeypatch):
    """Seen today: DELETE 200; the filed year's journal reads debit 10000 /
    credit 0."""
    site = books_site(tmp_path, monkeypatch)
    closed_year(site)

    status, _ = site.delete("fin_journal_lines", "j2025-cr", "ann")

    debit, credit = totals(site, "j2025")
    assert (debit, credit) == (10000, 10000), (
        f"DELETE answered {status}: closed-period journal j2025 is now debit {debit} / "
        f"credit {credit}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the delete path runs no hook: a posted journal inside a CLOSED period can "
    "be deleted by its owner, though hook_fin_journals refuses any edit to it, see "
    "config-inventory/hooks-actions.md"))
def test_a_closed_period_journal_cannot_be_deleted(tmp_path, monkeypatch):
    """Editing the journal is refused by the closed-period gate (409) -- the
    control. ann DELETEs it.

    Seen today: 200; FY2025's 10000 sale is gone from the journal list."""
    site = books_site(tmp_path, monkeypatch)
    closed_year(site)
    refused_by_hook(site.put("fin_journals", "j2025", "ann", {"description": "tidied"}),
                    "editing a closed-period journal", status=409)

    status, _ = site.delete("fin_journals", "j2025", "ann")

    assert site.exists("fin_journals", "j2025"), (
        f"DELETE answered {status}: the closed-period journal is gone")


# =============================================================================
# 4. receipt_lines / shipment_lines check only the NEW parent
# =============================================================================

def fulfilment_site(tmp_path, monkeypatch):
    return build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-catalog",
                       "app-orders", "app-receiving", "app-shipping"])


def received_delivery(site):
    """A purchase order for 10, received in full on a receipt that has been
    signed for; a second, open receipt against the same order."""
    ok(site.post("orders", "ann", {"id": "po1", "doc_type": "purchase", "number": "PO-1",
                                   "customer_name": "Supplier"}), "purchase order")
    ok(site.post("order_lines", "ann", {"id": "pol1", "order_id": "po1", "description": "mugs",
                                        "quantity": "10", "unit_price_cents": "500"}), "po line")
    ok(site.post("receipts", "ann", {"id": "rc1", "order_id": "po1"}), "receipt")
    ok(site.post("receipt_lines", "ann", {"id": "rl1", "receipt_id": "rc1",
                                          "order_line_id": "pol1", "quantity_received": "10"}),
       "receipt line")
    ok(site.put("receipts", "rc1", "ann", {"status": "received"}), "sign for the delivery")
    ok(site.post("receipts", "ann", {"id": "rc2", "order_id": "po1"}), "second receipt")
    refused_by_hook(site.put("receipt_lines", "rl1", "ann", {"quantity_received": "1"}),
                    "editing a line of a received receipt", status=409)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_receipt_lines reads only the new parent: a line can be moved out of a "
    "RECEIVED receipt into an open one, after which it is freely editable (10 -> 1), see "
    "config-inventory/hooks-actions.md"))
def test_a_line_cannot_be_moved_out_of_a_received_receipt(tmp_path, monkeypatch):
    """Editing the settled line in place is refused (409, "already
    received") -- the control. ann PUTs receipt_id=rc2 (an open receipt),
    then edits the quantity there.

    Seen today: both 200; the signed-for receipt rc1 has no lines and the
    line reads quantity_received 1 on rc2 -- nine received units have left
    the record of a settled delivery."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)

    moved, _ = site.put("receipt_lines", "rl1", "ann", {"receipt_id": "rc2"})
    edited, _ = site.put("receipt_lines", "rl1", "ann", {"quantity_received": "1"})

    stored = site.get("receipt_lines", "rl1")
    assert (stored["receipt_id"], stored["quantity_received"]) == ("rc1", "10"), (
        f"move answered {moved}, edit answered {edited}: the line is now on "
        f"{stored['receipt_id']} with quantity_received {stored['quantity_received']}")


def shipped_parcel(site):
    ok(site.post("orders", "ann", {"id": "so1", "doc_type": "sale", "number": "SO-1",
                                   "customer_name": "Customer"}), "sales order")
    ok(site.post("order_lines", "ann", {"id": "sol1", "order_id": "so1", "description": "mugs",
                                        "quantity": "3", "unit_price_cents": "900"}), "so line")
    ok(site.post("shipments", "ann", {"id": "sh1", "order_id": "so1"}), "shipment")
    ok(site.post("shipment_lines", "ann", {"id": "sl1", "shipment_id": "sh1",
                                           "order_line_id": "sol1", "quantity": "3"}),
       "shipment line")
    ok(site.put("shipments", "sh1", "ann", {"status": "packed"}), "pack")
    ok(site.put("shipments", "sh1", "ann", {"status": "shipped"}), "ship")
    ok(site.post("shipments", "ann", {"id": "sh2", "order_id": "so1"}), "second shipment")
    refused_by_hook(site.put("shipment_lines", "sl1", "ann", {"quantity": "1"}),
                    "editing a line of a shipped shipment", status=409)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_shipment_lines reads only the new parent: a line can be moved out of "
    "a SHIPPED shipment into an open one, after which it is freely editable (3 -> 1), see "
    "config-inventory/hooks-actions.md"))
def test_a_line_cannot_be_moved_out_of_a_shipped_shipment(tmp_path, monkeypatch):
    """The mirror image. Editing the shipped line in place is refused (409,
    "already shipped") -- the control. ann PUTs shipment_id=sh2, then edits
    the quantity.

    Seen today: both 200; the manifest the courier took (sh1) is empty and
    the line reads quantity 1 on the open sh2, so the order shows 1 of 3
    shipped and 2 more can be shipped again."""
    site = fulfilment_site(tmp_path, monkeypatch)
    shipped_parcel(site)

    moved, _ = site.put("shipment_lines", "sl1", "ann", {"shipment_id": "sh2"})
    edited, _ = site.put("shipment_lines", "sl1", "ann", {"quantity": "1"})

    stored = site.get("shipment_lines", "sl1")
    assert (stored["shipment_id"], stored["quantity"]) == ("sh1", "3"), (
        f"move answered {moved}, edit answered {edited}: the line is now on "
        f"{stored['shipment_id']} with quantity {stored['quantity']}")


def test_settled_receipt_and_shipment_lines_cannot_be_deleted_by_their_owner(tmp_path, monkeypatch):
    """REFUTES the delete half for these two collections: unlike payments,
    refunds, stock_moves, time_logs and the journals, the app-receiving and
    app-shipping permission rules grant the owner create/read/update only,
    so the unhooked delete path is closed by the permission layer (403)."""
    site = fulfilment_site(tmp_path, monkeypatch)
    received_delivery(site)
    shipped_parcel(site)

    for collection, record_id in (("receipt_lines", "rl1"), ("shipment_lines", "sl1"),
                                  ("receipts", "rc1"), ("shipments", "sh1")):
        status, body = site.delete(collection, record_id, "ann")
        assert status == 403 and body.get("code") == "forbidden", (collection, status, body)
        assert site.exists(collection, record_id)


# =============================================================================
# 5. hook_payments gates on invoices.total_cents, a stamped cache
# =============================================================================

@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_payments caps against invoices.total_cents, a value stamped by a "
    "best-effort reaction: with the total stale at 10000 over lines worth 4000, a 10000 "
    "payment is accepted, see config-inventory/hooks-actions.md"))
def test_an_overpayment_is_refused_when_the_stamped_total_is_stale(tmp_path, monkeypatch):
    """AGENTS.md: a gate must sum the evidence, not read the cache. The
    invoice's one line is 10000 and invoice_totals stamps total_cents 10000.
    The reaction then does not run for one write (handlers are best-effort
    and off by default; here the flag is dropped for the one request) while
    ann reduces the line to 4000. The lines now say 4000; the cache says
    10000.

    Seen today: a 10000 payment answers 201 -- 6000 more than the invoice's
    lines are worth -- and balance_due_cents reads 0."""
    site = payments_site(tmp_path, monkeypatch)
    monkeypatch.delenv(object_handlers.HANDLERS_ENABLED_ENV)
    ok(site.put("invoice_lines", "l1", "ann", {"unit_price_cents": "4000"}), "reduce the line")
    must(site.get("invoices", "inv1")["total_cents"] == "10000"
         and site.get("invoice_lines", "l1")["unit_price_cents"] == "4000",
         "the scenario needs a stale total over a cheaper line")

    status, _ = pay(site, "p1", 10000)

    assert net_received(site) <= 4000, (
        f"POST answered {status}: {net_received(site)} cents recorded against an invoice "
        f"whose lines total 4000 (stamped total_cents 10000)")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: the overpayment cap is a field the invoice owner can type: PUT "
    "total_cents=999999 on a 4000 invoice, then a 999999 payment is accepted, see "
    "config-inventory/hooks-actions.md"))
def test_an_overpayment_is_refused_when_the_owner_types_the_total(tmp_path, monkeypatch):
    """invoices.total_cents is "never typed by hand" by convention only (it
    is left owner-writable so the handler can write it; invoice_totals.py
    calls this "detection, not prevention"). No invoice_lines write follows,
    so nothing restamps it. The invoice's one line is 4000.

    Seen today: PUT total_cents=999999 answers 200, and a 999999 payment
    answers 201 against 4000 of lines."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.put("invoice_lines", "l1", "ann", {"unit_price_cents": "4000"}), "price the line")
    must(site.get("invoices", "inv1")["total_cents"] == "4000", "total not restamped to 4000")
    refused_by_hook(pay(site, "p0", 4001), "one cent over the real total", status=409)

    typed, _ = site.put("invoices", "inv1", "ann", {"total_cents": "999999"})
    status, _ = pay(site, "p1", 999999)

    assert net_received(site) <= 4000, (
        f"typing the total answered {typed}, the payment answered {status}: "
        f"{net_received(site)} cents recorded against an invoice whose lines total 4000")


def test_a_blank_or_unstamped_total_refuses_every_payment(tmp_path, monkeypatch):
    """REFUTES the "blank" half of finding 5: a blank total_cents is read as
    0, so the gate fails CLOSED -- every payment is refused, none is
    over-accepted. The same is true of an invoice whose total was never
    stamped because event handlers are off (the default): the cost is that
    no payment can be recorded at all, not that too much can."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.put("invoices", "inv1", "ann", {"total_cents": ""}), "blank the total")
    status, body = pay(site, "p1", 1)
    assert status == 409 and "remaining balance of 0 cents" in body["error"], (status, body)

    monkeypatch.delenv(object_handlers.HANDLERS_ENABLED_ENV)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Acme"}),
       "second invoice")
    ok(site.post("invoice_lines", "ann", {"id": "l2", "invoice_id": "inv2", "description": "work",
                                          "quantity": "1", "unit_price_cents": "10000"}), "line")
    assert site.get("invoices", "inv2")["total_cents"] == "0"
    status, body = pay(site, "p2", 1, invoice_id="inv2")
    assert status == 409 and "remaining balance of 0 cents" in body["error"], (status, body)
    assert site.rows("payments") == []


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_payments returns None (allow) when invoices.total_cents does not "
    "parse: with the stored cell reading '40.00', a 999999 payment is accepted, see "
    "config-inventory/hooks-actions.md"))
def test_an_overpayment_is_refused_when_the_stamped_total_does_not_parse(tmp_path, monkeypatch):
    """Reachability, stated plainly: schema validation refuses a non-integer
    total_cents on BOTH the HTTP path (400) and object_records (pinned
    below), so this row can only come from outside them -- a hand-edited or
    restored records.tsv, which is how this test makes it. Given such a row,
    the gate passes instead of refusing.

    Seen today: a 999999 payment answers 201 on an invoice whose lines total
    10000."""
    site = payments_site(tmp_path, monkeypatch)
    status, body = site.put("invoices", "inv1", "ann", {"total_cents": "40.00"})
    must(status == 400 and "must be an integer" in body.get("error", ""),
         f"validation no longer refuses a non-integer total: {status} {body}")

    path = site.data / "collections" / "invoices" / "records.tsv"
    header, *lines = path.read_text().split("\n")
    column = header.split("\t").index("total_cents")
    edited = []
    for line in lines:
        cells = line.split("\t")
        if cells[0] == "inv1":
            cells[column] = "40.00"
        edited.append("\t".join(cells))
    path.write_text("\n".join([header, *edited]))
    must(site.get("invoices", "inv1")["total_cents"] == "40.00", "the edited cell did not read back")

    status, _ = pay(site, "p1", 999999)

    assert net_received(site) <= 10000, (
        f"POST answered {status}: {net_received(site)} cents recorded against an invoice "
        f"whose lines total 10000 (unparseable total_cents '40.00')")


# =============================================================================
# 6. fail-open reads inside gates
# =============================================================================

def banking_site(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-finance", "app-banking"])
    ok(site.post("value_accounts", "ann", {"id": "bank-1", "name": "Checking", "kind": "bank"}),
       "bank account")
    return site


BANK_LINE = {"bank_account_id": "bank-1", "posted_on": "2026-07-02",
             "amount_cents": "150000", "description": "ACME CORP PAYMENT INV-1001"}


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: object_banking.existing_line_keys swallows a read error and answers 'no "
    "lines on file', so hook_bank_lines' duplicate gate fails open: the same 150000 "
    "statement line lands twice, see config-inventory/hooks-actions.md"))
def test_the_bank_line_duplicate_gate_refuses_when_its_read_fails(tmp_path, monkeypatch):
    """With the ledger readable, the same line again is refused (409,
    "already on file") -- the control. Then the helper's own read of
    bank_lines fails once (only that read; the write path's reads work).

    Seen today: 201; two identical 150000 lines on one bank account, i.e.
    300000 of deposits to reconcile where the bank reported 150000. The
    sibling hooks (usage_events, scans, wallet_entries) refuse in this
    situation; this one passes."""
    site = banking_site(tmp_path, monkeypatch)
    ok(site.post("bank_lines", "ann", {"id": "b1", **BANK_LINE}), "first line")
    refused_by_hook(site.post("bank_lines", "ann", {"id": "b2", **BANK_LINE}),
                    "duplicate line with a readable ledger", status=409)

    with failing_reads("bank_lines", "object_banking.py") as fired:
        status, _ = site.post("bank_lines", "ann", {"id": "b3", **BANK_LINE})
    must(fired == ["existing_line_keys"], f"the simulated failure fired in {fired}")

    lines = object_records.read_collection_records("bank_lines", base_dir=site.data)
    assert len(lines) == 1, (
        f"POST answered {status} while the duplicate check could not read: {len(lines)} "
        f"lines totalling {sum(int(l['amount_cents']) for l in lines)} for one 150000 deposit")


def bank_import_env(tmp_path, monkeypatch):
    data = tmp_path / "data"
    for package, name in (("app-banking", "value_accounts"), ("app-banking", "bank_import_profiles"),
                          ("app-banking", "bank_statement_imports"), ("app-banking", "bank_lines"),
                          ("app-finance", "fin_accounts")):
        stage_collection(data, package, name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    object_records.create_collection_record(
        "value_accounts", {"id": "bank-1", "name": "Checking", "kind": "bank", "owner_id": "ann"},
        base_dir=data)
    return data


COLUMN_MAP = {"date": "Date", "amount": "Amount", "description": "Description",
              "date_format": "%m/%d/%Y"}
JULY = ("Date,Description,Amount\n"
        "07/02/2026,ACME CORP PAYMENT INV-1001,1500.00\n"
        "07/05/2026,MONTHLY SERVICE FEE,-25.00\n")
JULY_AND_ONE_MORE = JULY + "07/09/2026,OFFICE SUPPLY CO,-142.35\n"


def import_csv(content):
    result = run_object("action_import_bank_csv",
                        {"_identity": {"user_id": "ann"}, "bank_account_id": "bank-1",
                         "column_map": COLUMN_MAP, "content": content}, "app-banking")
    must(result.ok, f"the import action crashed: {result}")
    return result.result


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: object_banking.find_import_by_file_hash swallows a read error and answers "
    "'never imported': re-importing the same file writes a second accepted import row "
    "instead of answering already_imported, see config-inventory/hooks-actions.md"))
def test_the_file_hash_gate_refuses_when_its_read_fails(tmp_path, monkeypatch):
    """Importing the same file twice answers already_imported -- the
    control. With the helper's read of bank_statement_imports failing, the
    file-level gate passes.

    Seen today: status 200, import_status "accepted", imported 0,
    duplicates 2: the line-level check (a different read, still working)
    saves the lines, but a SECOND bank_statement_imports row now claims the
    same file_hash. Money impact is indirect: the statement chain has a
    phantom import; with both reads down (see the next test) nothing is
    left."""
    data = bank_import_env(tmp_path, monkeypatch)
    first = import_csv(JULY)
    must(first.get("imported") == 2, f"first import: {first}")
    must(import_csv(JULY).get("already_imported") is True, "the control re-import was not caught")

    with failing_reads("bank_statement_imports", "object_banking.py") as fired:
        again = import_csv(JULY)
    must("find_import_by_file_hash" in fired, f"the simulated failure fired in {fired}")

    imports = object_records.read_collection_records("bank_statement_imports", base_dir=data)
    assert len(imports) == 1, (
        f"the re-import answered {({k: again.get(k) for k in ('status', 'import_status', 'imported', 'duplicates', 'already_imported', 'error')})}: "
        f"{len(imports)} import rows share file_hash "
        f"{sorted({row['file_hash'][:12] for row in imports})}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: object_banking.existing_line_keys swallows a read error, so "
    "action_import_bank_csv re-imports lines already on file: an overlapping statement "
    "lands 5 lines (net 280765) where the bank reported 3 (net 133265), see "
    "config-inventory/hooks-actions.md"))
def test_an_overlapping_statement_import_refuses_when_the_line_read_fails(tmp_path, monkeypatch):
    """The ordinary reason line-level dedupe exists: July's statement, then
    a later export that repeats July's two lines and adds one. With the
    ledger readable the import reports imported 1, duplicates 2 (the control
    is the passing test just below). Here the helper's read of bank_lines
    fails.

    Seen today: status 200, import_status "accepted", imported 3,
    duplicates 0 -- the 1500.00 deposit and the 25.00 fee are on file
    twice."""
    data = bank_import_env(tmp_path, monkeypatch)
    must(import_csv(JULY).get("imported") == 2, "first import")

    with failing_reads("bank_lines", "object_banking.py") as fired:
        again = import_csv(JULY_AND_ONE_MORE)
    must("existing_line_keys" in fired, f"the simulated failure fired in {fired}")

    lines = object_records.read_collection_records("bank_lines", base_dir=data)
    net = sum(int(line["amount_cents"]) for line in lines)
    assert (len(lines), net) == (3, 150000 - 2500 - 14235), (
        f"the import answered {({k: again.get(k) for k in ('status', 'import_status', 'imported', 'duplicates', 'error')})}: "
        f"{len(lines)} lines on file, net {net}")


def test_an_overlapping_statement_import_skips_lines_already_on_file(tmp_path, monkeypatch):
    """The control for the test above, and what correct looks like: with the
    ledger readable the overlapping export adds only the one new line."""
    data = bank_import_env(tmp_path, monkeypatch)
    assert import_csv(JULY).get("imported") == 2
    again = import_csv(JULY_AND_ONE_MORE)
    assert (again.get("imported"), again.get("duplicates")) == (1, 2), again
    lines = object_records.read_collection_records("bank_lines", base_dir=data)
    assert (len(lines), sum(int(line["amount_cents"]) for line in lines)) == (3, 133265)


SETTING = {"key": "inventory.journal.inventory_account"}


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_app_settings returns None (allow) when it cannot read app_settings: a "
    "second row for an already-configured key is accepted and silently loses to the "
    "first, see config-inventory/hooks-actions.md"))
def test_the_settings_key_gate_refuses_when_its_read_fails(tmp_path, monkeypatch):
    """Driven with the admin token: no rule lets a signed-in user write
    app_settings, so that is the only door to this hook (the 403 for ann is
    asserted first). A second row for the key is refused with the collection
    readable (409) -- the control. Then the hook's own read fails.

    Seen today: 201; two rows for inventory.journal.inventory_account, and
    every reader takes the first (1300), so the operator's new 1400 does
    nothing -- the stale-inventory-account incident the hook's docstring
    says it exists to prevent."""
    site = build_site(tmp_path, monkeypatch, ["app-settings"])
    status, body = site.post("app_settings", "ann", {"id": "s0", **SETTING, "value": "1200"})
    must(status == 403, f"a signed-in user reached app_settings: {status} {body}")
    ok(site.post("app_settings", "admin", {"id": "s1", **SETTING, "value": "1300"}), "first row")
    refused_by_hook(site.post("app_settings", "admin", {"id": "s2", **SETTING, "value": "1400"}),
                    "duplicate key with a readable collection", status=409)

    with failing_reads("app_settings", "hook/app_settings.py") as fired:
        status, _ = site.post("app_settings", "admin", {"id": "s3", **SETTING, "value": "1400"})
    must(fired == ["BEFORE_WRITE"], f"the simulated failure fired in {fired}")

    rows = [row for row in object_records.read_collection_records("app_settings", base_dir=site.data)
            if row["key"] == SETTING["key"]]
    assert len(rows) == 1, (
        f"POST answered {status} while the key check could not read: "
        f"{[(row['id'], row['value']) for row in rows]} all claim {SETTING['key']}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_stock_moves swallows an exception from the weighted-average read and "
    "silently stamps products.cost_cents instead: a sale of stock bought at 800 is "
    "costed at the typed-in 500, see config-inventory/hooks-actions.md"))
def test_a_sale_is_not_stamped_at_standard_cost_when_the_average_cannot_be_read(tmp_path, monkeypatch):
    """Standard cost 500; ten units actually bought at 800. A sale with the
    ledger readable is stamped 800 -- the control. Then object_stock's read
    of stock_moves fails for the next sale. The stamp is a point-in-time
    fact (doctrine #1): whatever is written is the cost of that sale for
    good.

    Seen today: 201 with unit_cost_cents 500 -- cost of sales understated by
    300 a unit, which the hook's own comment calls "how gross margin quietly
    becomes fiction". Correct is either the true average or a refusal."""
    site = stock_site(tmp_path, monkeypatch)
    ok(move(site, "m1", to_location_id="shelf", quantity="10", unit_cost_cents="800",
            reason="purchase"), "purchase at 800")
    control = ok(move(site, "m2", from_location_id="shelf", quantity="1", reason="sale"), "sale")
    must(control["unit_cost_cents"] == "800", f"the control sale was stamped {control}")

    with failing_reads("stock_moves", "object_stock.py") as fired:
        status, _ = move(site, "m3", from_location_id="shelf", quantity="1", reason="sale")
    must(fired, "the simulated failure never fired inside object_stock")

    stamped = [row["unit_cost_cents"] for row in
               object_records.read_collection_records("stock_moves", base_dir=site.data)
               if row["id"] == "m3"]
    assert stamped in ([], ["800"]), (
        f"POST answered {status} while the average could not be read: the sale was "
        f"stamped unit_cost_cents {stamped[0]} (true average 800, standard cost 500)")


# =============================================================================
# 7. dedupe checks that run before the write lock
# =============================================================================

def billing_site(tmp_path, monkeypatch):
    return build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-entities", "app-finance",
                       "app-invoices", "app-payments", "app-billing"])


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_usage_events' event_id dedupe runs before the write lock: two "
    "overlapping retries of one event both pass and both land, so 10 units are metered "
    "as 20, see config-inventory/hooks-actions.md"))
def test_two_overlapping_retries_of_one_usage_event_are_recorded_once(tmp_path, monkeypatch):
    """Serially the second is refused (409, "already recorded ... must not
    be billed twice") -- the control, with a different event. Then two
    requests for event evt-1 overlap: A's hook has passed, B runs to
    completion, A persists.

    Seen today: both 201; two usage_events rows for evt-1, quantity 10
    each."""
    site = billing_site(tmp_path, monkeypatch)
    usage = lambda record_id, event: site.post("usage_events", "ann", {
        "id": record_id, "event_id": event, "metric": "api_calls", "quantity": "10"})
    ok(usage("u0", "evt-0"), "control event")
    refused_by_hook(usage("u0b", "evt-0"), "serial retry", status=409)

    first, second = overlap_two_creates(monkeypatch, "usage_events",
                                        lambda: usage("u1", "evt-1"), lambda: usage("u2", "evt-1"))

    recorded = site.rows("usage_events", event_id="evt-1")
    assert len(recorded) == 1, (
        f"the overlapping requests answered {first[0]} and {second[0]}: "
        f"{len(recorded)} rows for evt-1, "
        f"{sum(Decimal(row['quantity']) for row in recorded)} units metered for 10 used")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_scans' content-hash dedupe runs before the write lock: the same "
    "receipt uploaded twice at once becomes two scans (and so two expenses), see "
    "config-inventory/hooks-actions.md"))
def test_two_overlapping_uploads_of_one_receipt_are_one_scan(tmp_path, monkeypatch):
    """Serially the second is refused (409, "already here as scan ...") --
    the control. Then two uploads of the same bytes overlap.

    Seen today: both 201; two scans with one content_sha256."""
    site = build_site(tmp_path, monkeypatch, ["app-views", "app-entities", "app-intake"])
    scan = lambda record_id, digest: site.post("scans", "ann", {
        "id": record_id, "filename": f"{record_id}.jpg", "content_sha256": digest})
    ok(scan("s0", "aaaa"), "control scan")
    refused_by_hook(scan("s0b", "aaaa"), "serial duplicate", status=409)

    first, second = overlap_two_creates(monkeypatch, "scans",
                                        lambda: scan("s1", "bbbb"), lambda: scan("s2", "bbbb"))

    stored = site.rows("scans", content_sha256="bbbb")
    assert len(stored) == 1, (
        f"the overlapping uploads answered {first[0]} and {second[0]}: "
        f"scans {[row['id'] for row in stored]} share one content hash")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_bank_lines' duplicate check runs before the write lock: one 150000 "
    "statement line posted twice at once lands twice, see config-inventory/hooks-actions.md"))
def test_two_overlapping_posts_of_one_bank_line_land_once(tmp_path, monkeypatch):
    """Serial duplicates are refused (see the fail-open test's control).
    Here two creates of the same line overlap.

    Seen today: both 201; two lines with the same line_hash on one bank
    account."""
    site = banking_site(tmp_path, monkeypatch)
    line = lambda record_id: site.post("bank_lines", "ann", {"id": record_id, **BANK_LINE})

    first, second = overlap_two_creates(monkeypatch, "bank_lines",
                                        lambda: line("b1"), lambda: line("b2"))

    stored = site.rows("bank_lines")
    assert len(stored) == 1, (
        f"the overlapping posts answered {first[0]} and {second[0]}: {len(stored)} lines "
        f"with line_hash {sorted({row['line_hash'][:12] for row in stored})}")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "FINDING: hook_app_settings' used-once key check runs before the write lock: two "
    "overlapping creates of one key both land and the second value is silently ignored, "
    "see config-inventory/hooks-actions.md"))
def test_two_overlapping_creates_of_one_setting_key_land_once(tmp_path, monkeypatch):
    """Admin token (the only writer of app_settings). Two creates of the
    same key overlap.

    Seen today: both 201; rows s1=1300 and s2=1400 for one key, readers take
    whichever is first in the file."""
    site = build_site(tmp_path, monkeypatch, ["app-settings"])
    setting = lambda record_id, value: site.post(
        "app_settings", "admin", {"id": record_id, **SETTING, "value": value})

    first, second = overlap_two_creates(monkeypatch, "app_settings",
                                        lambda: setting("s1", "1300"), lambda: setting("s2", "1400"))

    rows = site.rows("app_settings", key=SETTING["key"])
    assert len(rows) == 1, (
        f"the overlapping creates answered {first[0]} and {second[0]}: "
        f"{[(row['id'], row['value']) for row in rows]} all claim {SETTING['key']}")


# =============================================================================
# 8. approved_at is spelled +00:00 where created_at is spelled Z
# =============================================================================

def test_an_approval_instant_compares_correctly_whatever_its_spelling(tmp_path, monkeypatch):
    """LATENT, not a live bug: hook_time_logs (and hook_expenses, same line)
    stamp approved_at with datetime.isoformat() ("+00:00") while created_at
    is stamped "Z", and AGENTS.md warns the two do not compare as strings.
    Nothing in packages/ or the server compares, sorts or filters on
    approved_at by name today (grep), and the one generic comparer a caller
    can point at it -- the list API's ordered filters -- parses both sides
    (object_permissions._comparable_filter_pair). This pins that parse, so
    the test holds before and after the spelling is unified: approved_at is
    later than the same record's created_at, and a Z-spelled cutoff sees it
    that way even though as raw strings "+00:00" sorts below "Z"."""
    site = timers_site(tmp_path, monkeypatch)
    row = site.get("time_logs", "t1")
    approved = datetime.fromisoformat(row["approved_at"].replace("Z", "+00:00"))
    created = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    assert approved > created

    listed = lambda query: [r["id"] for r in site.call(
        "GET", "/collections/time_logs/records", "ann", query=query)[1]["records"]]
    cutoff = row["created_at"]                      # Z-spelled, strictly earlier
    assert listed(f"approved_at.gte={cutoff}") == ["t1"]
    assert listed(f"approved_at.lt={cutoff}") == []
