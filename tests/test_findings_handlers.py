"""FINDINGS: system handlers and scheduled runners, reproduced.

Every test here verifies one suspected bug from the read-only inventory in
config-inventory/handlers.md (section 3.5). Nothing is fixed by this file;
it only says, in a form that can be run, which of those suspicions are real.

How to read it:

* A test asserts the CORRECT behaviour -- the stamped total survives, the
  status follows the money, the schedule advances by its own period.
* Where the bug is real the test is ``xfail(strict=True)``: the suite stays
  green today and goes red the day somebody fixes it, which is the prompt to
  delete the marker.
* Where the suspicion was wrong (or is a platform FACT rather than a bug)
  the test is an ordinary passing one and its docstring says what was
  refuted and what prevents it.

Two rules keep a strict xfail from lying:

1. The assertion that states the finding raises ``FindingReproduced``, and
   every xfail marker says ``raises=FindingReproduced``. Setup and
   precondition checks are plain ``assert``. So a test that breaks for an
   unrelated reason -- a package that did not install, a refused write, a
   handler that returned early on a malformed payload -- FAILS instead of
   hiding inside the xfail.
2. Handlers are driven the way the server drives them. The dispatcher puts
   the RAW verb in ``request["action"]`` ("create"/"update"/"delete") and
   the participle only in ``request["event"]``, so nothing here hand-builds
   a payload where the real dispatcher can build it: writes go through the
   ASGI app with DBBASIC_ENABLE_EVENT_HANDLERS on, or -- for storage-level
   writers such as action_checkout -- through the change-log replay pass
   (DBBASIC_ENABLE_CHANGE_DISPATCH), which is the documented production
   route for those writes.

Nothing here opens a socket: Stripe events are signed locally and handed to
the webhook object, and "a collection could not be read" is a monkeypatched
OSError on object_records.read_collection_records.
"""

import ast
import asyncio
import contextlib
import hashlib
import hmac
import json
import socket
import time
import urllib.request
from pathlib import Path

import pytest

import object_cart
import object_change_dispatch
import object_computed
import object_daemon
import object_daemon_status
import object_execution
import object_handlers
import object_lines
import object_packages
import object_records
import object_server
import object_stripe
import python_object_runtime

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGES_ROOT = REPO_ROOT / "packages"
ADMIN_TOKEN = "findings-handlers-admin-token"

SHOP_PACKAGES = ("app-settings", "app-catalog", "app-orders", "app-invoices",
                 "app-payments", "app-shipping", "app-promotions", "app-shop")
BILLING_PACKAGES = ("app-settings", "app-finance", "app-invoices",
                    "app-payments", "app-billing")


class FindingReproduced(AssertionError):
    """Raised ONLY by the assertion that states a finding (see module doc)."""


def expect(actual, expected, what):
    """The finding's own assertion: exact values, named, both sides shown."""
    if actual != expected:
        raise FindingReproduced(f"{what}: expected {expected!r}, got {actual!r}")


def reproduced(message):
    raise FindingReproduced(message)


class Env:
    """One isolated install: a data dir, an object root, and the real doors.

    Packages are installed with object_packages.install_package (so handler
    objects land as kind="system", which is the only kind the handler index
    reads), and every write helper names which door it uses.
    """

    def __init__(self, tmp_path, monkeypatch):
        self.monkeypatch = monkeypatch
        self.data_dir = tmp_path / "data"
        self.object_root = tmp_path / "objects"
        self.object_root.mkdir()
        monkeypatch.setenv("DBBASIC_DATA_DIR", str(self.data_dir))
        monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(self.object_root))
        monkeypatch.setenv("DBBASIC_ADMIN_TOKEN", ADMIN_TOKEN)
        # A stock install: no reaction flag, no override root, no enforcement.
        for flag in (object_handlers.HANDLERS_ENABLED_ENV,
                     object_change_dispatch.ENABLE_ENV,
                     "DBBASIC_OVERRIDES_DIR",
                     "DBBASIC_ENABLE_PERMISSION_ENFORCEMENT"):
            monkeypatch.delenv(flag, raising=False)
        self.runtime = python_object_runtime.PythonObjectRuntime(
            base_dir=self.data_dir)

    # --- setup -----------------------------------------------------------
    def install(self, *packages):
        for package_id in packages:
            object_packages.install_package(
                package_id, root=PACKAGES_ROOT, base_dir=self.data_dir,
                object_roots=[self.object_root])
        object_handlers.invalidate()

    def setting(self, key, value):
        self.create("app_settings", {"key": key, "value": value})

    # --- storage-level door (what actions and runners use) -----------------
    def create(self, collection, record, **kwargs):
        return object_records.create_collection_record(
            collection, record, base_dir=self.data_dir, **kwargs)

    def update(self, collection, record_id, changes, actor="test"):
        return object_records.update_collection_record(
            collection, record_id, changes, base_dir=self.data_dir, actor=actor)

    def get(self, collection, record_id):
        return object_records.get_collection_record(
            collection, record_id, base_dir=self.data_dir)

    def rows(self, collection):
        return object_records.read_collection_records(
            collection, base_dir=self.data_dir)

    # --- executing an object directly (runners, actions, webhooks) ---------
    def execute(self, object_id, method="POST", **payload):
        return object_execution.execute_object(
            self.runtime,
            object_execution.ObjectExecutionRequest(
                object_id, method=method, payload=payload),
            roots=[self.object_root])

    def run(self, object_id, method="POST", **payload):
        result = self.execute(object_id, method, **payload)
        assert result.ok, (object_id, result.error)
        return result.result

    # --- the HTTP door, with the synchronous dispatcher ---------------------
    def enable_handlers(self):
        self.monkeypatch.setenv(object_handlers.HANDLERS_ENABLED_ENV, "true")
        object_handlers.invalidate()

    def http(self, method, path, body=None):
        """One request through the real ASGI app as the admin token."""
        async def call():
            messages = []
            sent = []

            async def receive():
                if not sent:
                    sent.append(True)
                    raw = json.dumps(body).encode() if body is not None else b""
                    return {"type": "http.request", "body": raw, "more_body": False}
                return {"type": "http.disconnect"}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "method": method, "path": path,
                "query_string": b"",
                "headers": [(b"accept", b"application/json"),
                            (b"content-type", b"application/json"),
                            (b"authorization", f"Token {ADMIN_TOKEN}".encode())],
                "client": ("127.0.0.1", 12345),
            }
            await object_server.app(scope, receive, send)
            start = next(m for m in messages if m["type"] == "http.response.start")
            payload = b"".join(m.get("body", b"") for m in messages
                               if m["type"] == "http.response.body")
            return start["status"], json.loads(payload.decode("utf-8"))

        return asyncio.run(call())

    def dispatch(self, collection, record_id, action):
        """The server's own synchronous dispatcher, for a write whose HTTP
        form needs an owner session (guarded transitions). It builds the
        payload and picks the handlers exactly as the HTTP path does."""
        object_server._dispatch_event_handlers(collection, record_id, action, None)

    # --- the change-log replay pass (storage-level writes) ------------------
    def start_change_dispatch(self):
        """Turn DBBASIC_ENABLE_CHANGE_DISPATCH on. The first pass only stamps
        the cursor (it never backfills), so call this BEFORE the writes."""
        self.monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
        first = object_change_dispatch.dispatch_pending(
            base_dir=self.data_dir, roots=[self.object_root])
        assert first["processed"] == 0
        time.sleep(0.002)   # the cursor is a microsecond timestamp

    def replay(self):
        """Replay passes until the change log is quiet; returns every
        dispatch that happened. A handler that failed to EXECUTE fails the
        test outright -- that would be a different bug from the one asserted."""
        results = []
        for _ in range(8):
            outcome = object_change_dispatch.dispatch_pending(
                base_dir=self.data_dir, roots=[self.object_root])
            assert outcome["errors"] == 0, outcome["results"]
            results.extend(outcome["results"])
            if not outcome["processed"]:
                return results
        raise AssertionError("change dispatch never went quiet")


@pytest.fixture
def env(tmp_path, monkeypatch):
    object_handlers.invalidate()
    yield Env(tmp_path, monkeypatch)
    object_handlers.invalidate()


@contextlib.contextmanager
def _unreadable(monkeypatch, collection):
    """Make ONE collection unreadable for the duration of a `with` block --
    a transient read failure (too many open files, a lock timeout). The
    patch is undone on exit, so nothing leaks into the rest of the test."""
    original = object_records.read_collection_records

    def flaky(name, *args, **kwargs):
        if name == collection:
            raise OSError(f"transient: {collection} could not be read")
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patcher:
        patcher.setattr(object_records, "read_collection_records", flaky)
        yield


def _money(record):
    return tuple(int(record.get(field) or 0)
                 for field in ("subtotal_cents", "tax_cents", "total_cents"))


# ===========================================================================
# The shop: checkout documents and the two totals folds (M1, M2, M18, D1)
# ===========================================================================

def _shop(env, *settings):
    env.install(*SHOP_PACKAGES)
    for key, value in settings:
        env.setting(key, value)
    env.create("products", {
        "id": "p1", "name": "Mug", "sku": "P1", "product_type": "service",
        "price_cents": "1400", "currency": "USD", "is_active": "true",
        "owner_id": "shop"})
    env.create("products", {
        "id": "p2", "name": "Loose tea (kg)", "sku": "P2",
        "product_type": "service", "price_cents": "333", "currency": "USD",
        # Sold by the kilo: a basket takes a fractional quantity only of
        # a product whose unit is a measure (object_cart.sold_by_measure).
        "unit": "kg", "is_active": "true", "owner_id": "shop"})


def _checkout(env, *, session="s1", product_id="p1", quantity="1", **payload):
    added = env.run("action_cart", session_token=session, action="add",
                    product_id=product_id, quantity=quantity)
    assert added.get("ok") is True, added
    placed = env.run("action_checkout", session_token=session,
                     customer_email="grace@example.test", **payload)
    assert placed.get("ok") is True and placed.get("invoice_id"), placed
    return placed


def _invoice_lines(env, invoice_id):
    return [line for line in env.rows("invoice_lines")
            if line["invoice_id"] == invoice_id]


def _order_lines(env, order_id):
    return [line for line in env.rows("order_lines")
            if line["order_id"] == order_id]


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M1: with shop.tax_shipping on only the postage line states a rate, so invoice_totals restates the document tax to the postage tax alone (2000/300/2300 becomes 2000/90/2090), see config-inventory/handlers.md")
def test_m1_checkout_invoice_keeps_its_tax_when_only_the_postage_line_states_a_rate(env):
    """Goods 1400 + postage 600 at 15% with taxable postage: the customer
    agreed to 2300 (tax 300 on the whole 2000). action_checkout stamps the
    rate on the postage line only, so the fold's "does any line state a
    rate?" guard is satisfied by that one line and the document's tax is
    replaced by the postage line's 90. The customer is then billed 210 less
    than they agreed to and the shop under-collects tax it still owes.

    Driven through the change-log replay, which is how invoice_lines written
    by action_checkout (storage level) reach this handler in production."""
    _shop(env, ("shop.tax_rate_bps", "1500"), ("shop.shipping_flat_cents", "600"),
          ("shop.tax_shipping", "true"))
    env.start_change_dispatch()
    placed = _checkout(env)
    assert (placed["subtotal_cents"], placed["shipping_cents"],
            placed["tax_cents"], placed["total_cents"]) == (1400, 600, 300, 2300)
    assert _money(env.get("invoices", placed["invoice_id"])) == (2000, 300, 2300)

    fired = [r for r in env.replay() if r["handler_id"] == "system_invoice_totals"]
    assert [(r["event"], r["action"], r["ok"]) for r in fired] == [
        ("invoice_lines.record.created", "create", True)] * 2

    expect(_money(env.get("invoices", placed["invoice_id"])), (2000, 300, 2300),
           "checkout invoice (subtotal, tax, total) after invoice_totals folded its lines")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M1: editing any line of a taxable-postage checkout invoice over the API (handlers on) restates its tax from 300 to 90 and its total from 2300 to 2090, see config-inventory/handlers.md")
def test_m1_editing_a_line_description_over_http_does_not_restate_the_invoice_tax(env):
    """The same fold reached the other way: a real PUT through the ASGI app
    with DBBASIC_ENABLE_EVENT_HANDLERS on. The edit changes a description
    and no money at all, yet the invoice total drops by 210."""
    _shop(env, ("shop.tax_rate_bps", "1500"), ("shop.shipping_flat_cents", "600"),
          ("shop.tax_shipping", "true"))
    placed = _checkout(env)
    assert _money(env.get("invoices", placed["invoice_id"])) == (2000, 300, 2300)
    goods = next(line for line in _invoice_lines(env, placed["invoice_id"])
                 if line["description"] == "Mug")

    env.enable_handlers()
    status, body = env.http(
        "PUT", f"/collections/invoice_lines/records/{goods['id']}",
        {"description": "Mug (gift wrapped)"})
    assert status == 200, body
    assert env.get("invoice_lines", goods["id"])["description"] == "Mug (gift wrapped)"

    expect(_money(env.get("invoices", placed["invoice_id"])), (2000, 300, 2300),
           "checkout invoice (subtotal, tax, total) after a description-only line edit")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M2: order_totals restates a checkout order's total to subtotal + tax, dropping the postage action_checkout stamped (2116 becomes 1516), see config-inventory/handlers.md")
def test_m2_checkout_order_total_keeps_the_postage_the_buyer_owes(env):
    """The documented live numbers: 1400 goods + 600 postage + 116 tax =
    2116. action_checkout stamps orders.total_cents as "what the buyer
    owes"; order_totals defines it as "what its own lines come to" and
    rewrites it to 1400 + 116. The order then disagrees with its own invoice
    (2116) by exactly the postage, and the confirmation email -- which prints
    orders.total_cents -- quotes the customer 6.00 less than they are billed.

    Driven through the change-log replay of the order line action_checkout
    wrote."""
    _shop(env, ("shop.tax_rate_bps", "825"), ("shop.shipping_flat_cents", "600"))
    env.start_change_dispatch()
    placed = _checkout(env)
    assert (placed["subtotal_cents"], placed["shipping_cents"],
            placed["tax_cents"], placed["total_cents"]) == (1400, 600, 116, 2116)
    assert _money(env.get("orders", placed["order_id"])) == (1400, 116, 2116)

    fired = [r for r in env.replay() if r["handler_id"] == "system_order_totals"]
    assert [(r["event"], r["action"], r["ok"]) for r in fired] == [
        ("order_lines.record.created", "create", True)]

    order = env.get("orders", placed["order_id"])
    assert (int(order["subtotal_cents"]), int(order["tax_cents"])) == (1400, 116)
    expect(int(order["total_cents"]), 2116,
           "checkout order total_cents after order_totals folded its lines")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M2: order_totals restates a discounted checkout order to subtotal + tax, putting the promotion discount back on (1212 becomes 1492), see config-inventory/handlers.md")
def test_m2_checkout_order_total_keeps_the_promotion_discount(env):
    """The other half of the same restatement: 1400 goods, 20% off (280),
    8.25% tax on the discounted 1120 = 92, so the buyer owes 1212. The fold
    knows nothing about the redemption and writes 1400 + 92 = 1492 -- an
    order that says the customer owes 2.80 more than the invoice does.

    Driven by a real PUT (a packer's note on the line) with handlers on."""
    _shop(env, ("shop.tax_rate_bps", "825"))
    env.create("promotions", {
        "id": "pr1", "code": "SPRING20", "kind": "percent", "value": "2000",
        "is_active": "true", "stacking": "never", "owner_id": "shop"})
    placed = _checkout(env, promo_code="SPRING20")
    assert (placed["subtotal_cents"], placed["shipping_cents"],
            placed["discount_cents"], placed["tax_cents"],
            placed["total_cents"]) == (1400, 0, 280, 92, 1212)
    assert _money(env.get("orders", placed["order_id"])) == (1400, 92, 1212)
    line = _order_lines(env, placed["order_id"])[0]

    env.enable_handlers()
    status, body = env.http(
        "PUT", f"/collections/order_lines/records/{line['id']}",
        {"description": "Mug (blue)"})
    assert status == 200, body

    order = env.get("orders", placed["order_id"])
    assert (int(order["subtotal_cents"]), int(order["tax_cents"])) == (1400, 92)
    expect(int(order["total_cents"]), 1212,
           "discounted checkout order total_cents after order_totals folded its lines")


def test_d1_the_shop_cart_regression_payload_returns_before_the_fold(env):
    """D1 CONFIRMED by tracing, pinned here as a fact.

    tests/test_shop_cart.py::test_a_totals_recompute_never_zeroes_tax_it_cannot_see
    fires system_invoice_totals with
    {"collection": "invoice_lines", "action": "created", "record_id": ""}.
    invoice_totals.EVENT returns at its first guard (`not record_id`), so
    neither _sync_triggering_line nor _recompute_invoice runs and that test
    passes whether or not the "fold must not replace a value it cannot
    reproduce" guard exists.

    Proof that the payload is inert: change a line so that a recompute WOULD
    move the invoice, fire that exact payload, and nothing moves; fire the
    real dispatcher's payload and the invoice follows the line."""
    _shop(env, ("shop.tax_rate_bps", "825"), ("shop.shipping_flat_cents", "600"))
    placed = _checkout(env)
    invoice_id = placed["invoice_id"]
    assert _money(env.get("invoices", invoice_id)) == (2000, 116, 2116)
    goods = next(line for line in _invoice_lines(env, invoice_id)
                 if line["description"] == "Mug")
    # A line added rather than one repriced: an issued line's price changes
    # only by a void now (object_corrections), and adding 100 moves the
    # fold exactly as repricing the mug from 1400 to 1500 used to.
    env.create("invoice_lines", {"invoice_id": invoice_id, "description": "Gift wrap",
                                 "quantity": "1", "unit_price_cents": "100",
                                 "owner_id": "shop"})

    as_test_shop_cart_sends_it = env.run(
        "system_invoice_totals", "EVENT",
        collection="invoice_lines", action="created", record_id="")
    assert as_test_shop_cart_sends_it == {
        "ok": True, "skipped": "not an invoice_lines event"}
    assert _money(env.get("invoices", invoice_id)) == (2000, 116, 2116)

    as_the_dispatcher_sends_it = env.run(
        "system_invoice_totals", "EVENT",
        event="invoice_lines.record.updated", collection="invoice_lines",
        record_id=goods["id"], action="update")
    assert as_the_dispatcher_sends_it == {
        "ok": True, "invoice_id": invoice_id, "changed": True}
    assert _money(env.get("invoices", invoice_id)) == (2100, 116, 2216)


def test_d1_the_fold_keeps_document_level_tax_when_no_line_states_a_rate(env):
    """The regression test the 21.16 incident should have: the same sale
    (1400 goods + 600 postage + 116 tax computed once on the document, no
    rate on any line), with invoice_totals actually run for every line the
    way the dispatcher runs it -- raw verb, real record ids. The guard holds:
    the invoice stays 2000/116/2116 instead of being restated to 2000/0/2000.

    (That this test has teeth was checked outside the checkout: with the
    `any_line_states_a_rate` branch removed from a scratch copy of the
    handler, the same steps give 2000/0/2000.)"""
    _shop(env, ("shop.tax_rate_bps", "825"), ("shop.shipping_flat_cents", "600"))
    placed = _checkout(env)
    invoice_id = placed["invoice_id"]
    assert placed["total_cents"] == 2116
    lines = _invoice_lines(env, invoice_id)
    assert sorted(line["description"] for line in lines) == ["Mug", "Shipping"]
    assert all(not line["tax_rate_bps"] for line in lines)

    for line in lines:
        result = env.run(
            "system_invoice_totals", "EVENT",
            event="invoice_lines.record.created", collection="invoice_lines",
            record_id=line["id"], action="create")
        assert result == {"ok": True, "invoice_id": invoice_id, "changed": False}

    assert _money(env.get("invoices", invoice_id)) == (2000, 116, 2116)


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M18: object_cart.tax_cents rounds half-up and object_lines.line_amounts floors for the same line_tax_cents (650 at 8.25% is 54 in the cart and 53 on the line), see config-inventory/handlers.md")
def test_m18_the_cart_and_the_line_fold_agree_on_the_tax_of_one_line():
    """650 cents of postage at 825 bps is 53.625. action_checkout stamps the
    postage line's line_tax_cents with object_cart.tax_cents; invoice_totals
    recomputes the same field with object_lines.line_amounts."""
    cart_tax = object_cart.tax_cents(650, 825)
    line_tax = object_lines.line_amounts(
        {"quantity": "1", "unit_price_cents": "650", "tax_rate_bps": "825"}
    )["line_tax_cents"]
    assert {cart_tax, line_tax} <= {53, 54}
    expect(line_tax, cart_tax,
           "line_tax_cents for 650 cents at 825 bps: object_lines vs object_cart")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M18: invoice_totals restates the postage line's stamped line_tax_cents with the other rounding rule (54 becomes 53), see config-inventory/handlers.md")
def test_m18_invoice_totals_leaves_the_stamped_postage_line_tax_alone(env):
    """End to end: checkout stamps 54 on the postage line; the first event
    for that line makes invoice_totals write 53 over it."""
    _shop(env, ("shop.tax_rate_bps", "825"), ("shop.shipping_flat_cents", "650"),
          ("shop.tax_shipping", "true"))
    placed = _checkout(env)
    postage = next(line for line in _invoice_lines(env, placed["invoice_id"])
                   if line["description"] == "Shipping")
    assert (postage["line_total_cents"], postage["tax_rate_bps"],
            postage["line_tax_cents"]) == ("650", "825", "54")

    env.enable_handlers()
    status, body = env.http(
        "PUT", f"/collections/invoice_lines/records/{postage['id']}",
        {"description": "Shipping (tracked)"})
    assert status == 200, body

    expect(env.get("invoice_lines", postage["id"])["line_tax_cents"], "54",
           "postage line_tax_cents after invoice_totals synced the line")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M18: the cart rounds a fractional-quantity line half-up and order_totals floors it, so a 1.5 x 3.33 order line stamped 500 is restated to 499, see config-inventory/handlers.md")
def test_m18_order_totals_leaves_a_fractional_quantity_line_total_alone(env):
    """The same disagreement on line_total_cents: 1.5 x 333 = 499.5, which
    object_cart.line_total_cents rounds to 500 (what the shopper was shown
    and agreed to) and object_lines floors to 499."""
    assert object_cart.line_total_cents("1.5", 333) == 500
    _shop(env, ("shop.tax_rate_bps", "0"))
    placed = _checkout(env, product_id="p2", quantity="1.5")
    assert placed["subtotal_cents"] == 500
    line = _order_lines(env, placed["order_id"])[0]
    assert (line["quantity"], line["unit_price_cents"],
            line["line_total_cents"]) == ("1.5", "333", "500")

    env.enable_handlers()
    status, body = env.http(
        "PUT", f"/collections/order_lines/records/{line['id']}",
        {"description": "Loose tea, 1.5 kg"})
    assert status == 200, body

    expect(env.get("order_lines", line["id"])["line_total_cents"], "500",
           "order line_total_cents (1.5 x 333) after order_totals synced the line")


# ===========================================================================
# Invoice status follows the money (M3, M4)
# ===========================================================================

def _invoice(env, invoice_id, total="2000", owner="u1"):
    """An issued invoice, written the way checkout and the biller write it."""
    return env.create("invoices", {
        "id": invoice_id, "number": invoice_id.upper(), "customer_name": "Ada",
        "status": "sent", "issue_date": "2026-11-01", "due_date": "2026-12-31",
        "subtotal_cents": total, "total_cents": total, "owner_id": owner})


def _pay_over_http(env, payment_id, invoice_id, amount):
    status, body = env.http("POST", "/collections/payments/records", {
        "id": payment_id, "invoice_id": invoice_id, "amount_cents": str(amount),
        "method": "card", "received_on": "2026-11-02", "owner_id": "u1"})
    assert status == 201, body


def _refund_over_http(env, refund_id, payment_id, invoice_id, amount):
    status, body = env.http("POST", "/collections/refunds/records", {
        "id": refund_id, "payment_id": payment_id, "invoice_id": invoice_id,
        "amount_cents": str(amount), "refunded_on": "2026-11-03",
        "owner_id": "u1"})
    assert status == 201, body


def _paid_state(env, invoice_id):
    invoice = env.get("invoices", invoice_id)
    return (invoice["status"], int(invoice["amount_paid_cents"] or 0),
            int(invoice["balance_due_cents"] or 0))


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M3: invoice_status computes paid -> sent for a fully refunded invoice, the invoices ladder refuses it (paid allows only partial) and the error is swallowed, so the invoice stays paid with 20.00 owing, see config-inventory/handlers.md")
def test_m3_a_fully_refunded_invoice_does_not_stay_paid(env):
    """Pay 2000, refund 2000, both over HTTP with handlers on. The derived
    fields are right (paid 0, balance 2000) and the status is not: every
    list, the aging pass and system_shop_fulfillment keep reading `paid`."""
    env.install("app-settings", "app-invoices", "app-payments")
    env.enable_handlers()
    _invoice(env, "inv1")
    _pay_over_http(env, "pay1", "inv1", 2000)
    assert _paid_state(env, "inv1") == ("paid", 2000, 0)

    _refund_over_http(env, "ref1", "pay1", "inv1", 2000)
    status, paid, balance = _paid_state(env, "inv1")
    assert (paid, balance) == (0, 2000)
    if status == "paid":
        reproduced("invoice with amount_paid_cents 0 and balance_due_cents 2000 "
                   "after a full refund still has status 'paid'")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M3: a bounced payment leaves its invoice paid, because the paid -> sent move invoice_status computes is refused by the ladder and swallowed, see config-inventory/handlers.md")
def test_m3_a_bounced_payment_does_not_leave_the_invoice_paid(env):
    """A cheque is recorded, the invoice flips to paid, the cheque bounces
    (payments.status received -> bounced, written at storage level the way
    action_resolve_bank_line does and replayed from the change log)."""
    env.install("app-settings", "app-invoices", "app-payments")
    env.start_change_dispatch()
    _invoice(env, "inv1")
    env.create("payments", {
        "id": "pay1", "invoice_id": "inv1", "amount_cents": "2000",
        "method": "check", "received_on": "2026-11-02", "status": "received",
        "owner_id": "u1"})
    env.replay()
    assert _paid_state(env, "inv1") == ("paid", 2000, 0)

    env.update("payments", "pay1", {"status": "bounced"},
               actor="action_resolve_bank_line")
    fired = [r for r in env.replay() if r["handler_id"] == "system_invoice_status"]
    assert [(r["event"], r["action"]) for r in fired] == [
        ("payments.record.updated", "update")]

    status, paid, balance = _paid_state(env, "inv1")
    assert (paid, balance) == (0, 2000)
    if status == "paid":
        reproduced("invoice whose only payment bounced (amount_paid_cents 0, "
                   "balance_due_cents 2000) still has status 'paid'")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M3: invoice_status computes partial -> sent when a part payment is refunded in full, the ladder refuses it (partial allows paid/void/overdue) and the error is swallowed, so the invoice stays partial with nothing paid, see config-inventory/handlers.md")
def test_m3_a_part_payment_refunded_in_full_does_not_leave_the_invoice_partial(env):
    env.install("app-settings", "app-invoices", "app-payments")
    env.enable_handlers()
    _invoice(env, "inv1")
    _pay_over_http(env, "pay1", "inv1", 500)
    assert _paid_state(env, "inv1") == ("partial", 500, 1500)

    _refund_over_http(env, "ref1", "pay1", "inv1", 500)
    status, paid, balance = _paid_state(env, "inv1")
    assert (paid, balance) == (0, 2000)
    if status == "partial":
        reproduced("invoice with amount_paid_cents 0 after its only part "
                   "payment was refunded still has status 'partial'")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M4: invoice_status now follows a deleted payment (before-image) and computes paid -> sent, but the invoices ladder refuses paid -> sent -- the same open owner decision as M3 (refunded-or-bounced-invoice-stays-paid) -- and invoice_aging never visits paid invoices, so the invoice stays paid with the whole balance owing, see config-inventory/handlers.md")
def test_m4_deleting_a_payment_un_pays_the_invoice_at_the_latest_by_the_aging_pass(env):
    """Payments are owner-deletable (app-payments/permissions/rules.json).
    The delete goes through the ASGI app with handlers on, and then the
    aging pass the handler's own comment defers to is run as well."""
    env.install("app-settings", "app-invoices", "app-payments")
    env.enable_handlers()
    _invoice(env, "inv1")
    _pay_over_http(env, "pay1", "inv1", 2000)
    assert _paid_state(env, "inv1") == ("paid", 2000, 0)

    status, body = env.http("DELETE", "/collections/payments/records/pay1")
    assert status == 200, body
    assert env.rows("payments") == []
    aging = env.run("system_invoice_aging", today="2026-12-01")
    assert aging["ok"] is True

    status, paid, balance = _paid_state(env, "inv1")
    assert (paid, balance) == (0, 2000)
    if status == "paid":
        reproduced("invoice whose only payment was deleted (amount_paid_cents "
                   "0, balance_due_cents 2000) is still 'paid' after "
                   "invoice_status and invoice_aging both ran")


def test_m4_deleting_a_refund_restores_the_paid_status(env):
    """Pay 2000, refund 800 (invoice correctly drops to partial), then the
    refund is deleted as entered in error. Paid 2000 of 2000, balance 0 --
    and the invoice keeps saying partial, so it is dunned for money that is
    not owed."""
    env.install("app-settings", "app-invoices", "app-payments")
    env.enable_handlers()
    assert object_handlers.get_handlers("payments.record.deleted") == [
        "system_invoice_status"]
    _invoice(env, "inv1")
    _pay_over_http(env, "pay1", "inv1", 2000)
    _refund_over_http(env, "ref1", "pay1", "inv1", 800)
    assert _paid_state(env, "inv1") == ("partial", 1200, 800)

    status, body = env.http("DELETE", "/collections/refunds/records/ref1")
    assert status == 200, body
    aging = env.run("system_invoice_aging", today="2026-12-01")
    assert aging["ok"] is True

    status, paid, balance = _paid_state(env, "inv1")
    assert (paid, balance) == (2000, 0)
    expect(status, "paid",
           "status of an invoice paid 2000 of 2000 after its refund was deleted")


# ===========================================================================
# Recurring journals (M8)
# ===========================================================================

RECURRING_LINES = json.dumps([
    {"account_id": "acct-rent", "debit_cents": 1000, "credit_cents": 0},
    {"account_id": "acct-cash", "debit_cents": 0, "credit_cents": 1000},
])


def _finance(env):
    env.install("app-settings", "app-finance")
    for account_id, kind in (("acct-rent", "expense"), ("acct-cash", "asset"),
                             ("acct-reimb", "liability")):
        env.create("fin_accounts", {
            "id": account_id, "name": account_id, "code": account_id,
            "account_type": kind, "owner_id": "u1"})


def _template(env, template_id, frequency, next_run):
    env.create("fin_recurring", {
        "id": template_id, "name": template_id,
        "template_lines": RECURRING_LINES, "frequency": frequency,
        "next_run": next_run, "auto_post": "true", "is_active": "true",
        "owner_id": "u1"})


def _recurring_journals(env):
    return sorted(journal["generated_from"] for journal in env.rows("fin_journals")
                  if journal["generated_from"].startswith("fin_recurring/"))


def test_m8_weekly_monthly_and_yearly_schedules_advance_by_their_own_period(env):
    """The control: the three frequencies _advance knows are right, so the
    two xfails below fail for the frequency and nothing else."""
    _finance(env)
    _template(env, "weekly", "weekly", "2026-03-10")
    _template(env, "monthly", "monthly", "2026-03-10")
    _template(env, "yearly", "yearly", "2026-03-10")
    result = env.run("system_fin_recurring_runner", today="2026-03-10")
    assert result["ran"] == 3
    assert {t["id"]: (t["last_run"], t["next_run"])
            for t in env.rows("fin_recurring")} == {
        "weekly": ("2026-03-10", "2026-03-17"),
        "monthly": ("2026-03-10", "2026-04-10"),
        "yearly": ("2026-03-10", "2027-03-10")}


def test_m8_a_daily_schedule_advances_by_one_day(env):
    """A daily accrual books once and then goes quiet for a month: 30 of
    every 31 entries are never composed."""
    _finance(env)
    _template(env, "daily", "daily", "2026-03-10")
    result = env.run("system_fin_recurring_runner", today="2026-03-10")
    assert result["ran"] == 1
    assert _recurring_journals(env) == ["fin_recurring/daily:2026-03-10"]
    expect(env.get("fin_recurring", "daily")["next_run"], "2026-03-11",
           "next_run of a daily template after its 2026-03-10 run")


def test_m8_a_quarterly_schedule_advances_by_three_months(env):
    """A quarterly adjusting entry is composed every month instead: the
    expense is booked three times over in each quarter."""
    _finance(env)
    _template(env, "quarterly", "quarterly", "2026-03-10")
    result = env.run("system_fin_recurring_runner", today="2026-03-10")
    assert result["ran"] == 1
    expect(env.get("fin_recurring", "quarterly")["next_run"], "2026-06-10",
           "next_run of a quarterly template after its 2026-03-10 run")


def test_m8_a_yearly_schedule_from_feb_29_does_not_block_the_templates_after_it(env):
    """`date.replace(year=2029)` on 2028-02-29 raises. The leap template has
    already composed its journal and never advances, so it raises again on
    every pass and the rent template behind it never runs at all."""
    _finance(env)
    _template(env, "a-leap", "yearly", "2028-02-29")
    _template(env, "b-rent", "monthly", "2028-02-29")

    first = env.execute("system_fin_recurring_runner", today="2028-02-29")
    second = env.execute("system_fin_recurring_runner", today="2028-03-01")
    journals = _recurring_journals(env)
    assert "fin_recurring/a-leap:2028-02-29" in journals
    if not first.ok or not second.ok:
        failed = first if not first.ok else second
        assert "ValueError: day 29 must be in range" in failed.error.message, (
            failed.error.message)
        reproduced("the pass raised on the Feb 29 yearly template; journals "
                   f"composed across two runs: {journals}; b-rent next_run "
                   f"still {env.get('fin_recurring', 'b-rent')['next_run']!r}")
    expect("fin_recurring/b-rent:2028-02-29" in journals, True,
           "the monthly template after the leap-day one was composed")


def test_m8_a_skipped_compose_does_not_consume_the_period(env):
    """fin_journals cannot be read for one pass. The composer correctly
    declines to risk a duplicate -- and the runner then advances the
    template past the period anyway, so the healthy pass a minute later has
    nothing due and March's entry is simply missing from the books."""
    _finance(env)
    _template(env, "rent", "monthly", "2026-03-10")

    with _unreadable(env.monkeypatch, "fin_journals"):
        during = env.run("system_fin_recurring_runner", today="2026-03-10")
    assert during["results"] == [{"template": "rent", "journal": "", "posted": False}]
    assert env.rows("fin_journals") == []

    env.run("system_fin_recurring_runner", today="2026-03-10")
    expect(_recurring_journals(env), ["fin_recurring/rent:2026-03-10"],
           "journals for the 2026-03-10 period once the books were readable again "
           f"(template next_run is {env.get('fin_recurring', 'rent')['next_run']!r})")


# ===========================================================================
# Shipping: cost of goods, the status ladder, the confirmation link (M5, S5, R7)
# ===========================================================================

def _warehouse(env, *extra_packages):
    env.install("app-settings", "app-catalog", "app-orders", "app-shipping",
                "app-finance", *extra_packages)
    for key, value in (("shop.stock_location", "loc-shelf"),
                       ("shop.customer_location", "loc-customer"),
                       ("inventory.journal.inventory_account", "acct-inventory"),
                       ("inventory.journal.sale_account", "acct-cogs"),
                       ("inventory.journal.cogs_account", "acct-cogs"),
                       ("inventory.journal.shrinkage_account", "acct-shrinkage")):
        env.setting(key, value)
    for account_id in ("acct-inventory", "acct-cogs", "acct-shrinkage"):
        env.create("fin_accounts", {
            "id": account_id, "name": account_id, "code": account_id,
            "account_type": "asset", "owner_id": "shop"})
    for location_id in ("loc-shelf", "loc-customer"):
        env.create("locations", {"id": location_id, "name": location_id,
                                 "owner_id": "shop"})
    env.create("products", {
        "id": "p1", "name": "Enamel Mug", "sku": "P1", "product_type": "physical",
        "cost_cents": "250", "price_cents": "1200", "owner_id": "shop"})
    env.create("stock_moves", {
        "id": "mv-purchase", "product_id": "p1", "to_location_id": "loc-shelf",
        "quantity": "10", "unit_cost_cents": "250", "reason": "purchase",
        "occurred_at": "2026-06-01", "owner_id": "shop"})
    env.create("orders", {
        "id": "o1", "doc_type": "sale", "number": "SO-1", "customer_name": "Ada",
        "customer_email": "ada@example.test", "status": "confirmed",
        "order_date": "2026-07-01", "owner_id": "shop"})
    env.create("order_lines", {
        "id": "ol1", "order_id": "o1", "product_id": "p1", "description": "Mug",
        "quantity": "3", "unit_price_cents": "1200", "line_total_cents": "3600",
        "owner_id": "shop"})
    env.create("order_lines", {
        "id": "ol2", "order_id": "o1", "product_id": "p1",
        "description": "Mug, second box", "quantity": "1",
        "unit_price_cents": "1200", "line_total_cents": "1200",
        "owner_id": "shop"})


def _shipment(env, shipment_id, *lines):
    env.create("shipments", {"id": shipment_id, "order_id": "o1",
                             "direction": "outbound", "status": "packed",
                             "owner_id": "shop"})
    for order_line_id, quantity in lines:
        env.create("shipment_lines", {
            "id": f"{shipment_id}-{order_line_id}", "shipment_id": shipment_id,
            "order_line_id": order_line_id, "product_id": "p1",
            "description": "Mug", "quantity": quantity, "owner_id": "shop"})


def _move_shipment(env, shipment_id, status):
    """The warehouse marks a parcel (a guarded transition, so written at
    storage level by the owner) and the change log is replayed."""
    env.update("shipments", shipment_id, {"status": status}, actor="shop")
    return env.replay()


def test_m5_shipping_a_sale_books_its_cost_of_goods(env):
    """Three mugs bought at 250 leave the shelf: the books should show DR
    cost of goods sold 750 / CR inventory 750. The real chain is shipment
    -> order_fulfillment -> stock move -> system_stock_books, all replayed
    from the change log here. tests/test_cogs_on_sale.py proves the last
    link only, by staging the move with a hand-written cost."""
    _warehouse(env)
    env.start_change_dispatch()
    _shipment(env, "s1", ("ol1", "3"))
    fired = _move_shipment(env, "s1", "shipped")

    sales = [move for move in env.rows("stock_moves") if move["reason"] == "sale"]
    assert [(move["product_id"], move["quantity"], move["reference"])
            for move in sales] == [("p1", "3", "shipments/s1:line/s1-ol1 SO-1")]
    assert ("stock_moves.record.created", "system_stock_books") in [
        (r["event"], r["handler_id"]) for r in fired if r["record_id"] == sales[0]["id"]]

    cogs_debits = [
        int(line["debit_cents"]) for line in env.rows("fin_journal_lines")
        if line["account_id"] == "acct-cogs"]
    if not cogs_debits:
        reproduced("no cost-of-goods journal after a 3 x 250 sale shipped; the "
                   f"sale move's unit_cost_cents is {sales[0]['unit_cost_cents']!r} "
                   f"and fin_journals holds {len(env.rows('fin_journals'))} rows")
    expect(cogs_debits, [750], "cost of goods sold debits for the shipped sale")


def test_s5_an_order_with_a_lost_parcel_drops_back_to_partial(env):
    _warehouse(env)
    env.start_change_dispatch()
    _shipment(env, "s1", ("ol1", "3"))
    _shipment(env, "s2", ("ol2", "1"))
    _move_shipment(env, "s1", "shipped")
    assert env.get("orders", "o1")["status"] == "partial"
    _move_shipment(env, "s2", "shipped")
    assert env.get("orders", "o1")["status"] == "shipped"

    _move_shipment(env, "s2", "lost")
    assert env.get("shipments", "s2")["status"] == "lost"
    expect(env.get("orders", "o1")["status"], "partial",
           "order status after one of its two shipped parcels was lost")


def test_s5_an_order_whose_only_parcel_was_lost_is_back_in_the_pick_queue(env):
    """With every counted shipment gone the derivation returns "" and the
    order is left where it was. Nothing tells anybody the customer still
    has not received anything."""
    _warehouse(env)
    env.start_change_dispatch()
    assert env.run("system_order_attention", "COUNT") == {
        "count": 1, "detail": "4 units to pick"}
    _shipment(env, "s1", ("ol1", "3"), ("ol2", "1"))
    _move_shipment(env, "s1", "shipped")
    assert env.get("orders", "o1")["status"] == "shipped"
    assert env.run("system_order_attention", "COUNT")["count"] == 0

    _move_shipment(env, "s1", "lost")
    count = env.run("system_order_attention", "COUNT")["count"]
    expect(count, 1,
           "orders awaiting picking after the only parcel was lost (order "
           f"status is {env.get('orders', 'o1')['status']!r})")


def test_r7_the_confirmation_email_of_a_hand_entered_order_carries_its_tracking_link(env):
    """A confirmed order entered over the API (not a web checkout, which
    mints its own token). Both handlers fire on the one write; the token
    exists a moment after the email that needed it was queued. A later
    event on the order does not help: the `confirmed` marker is already in
    the outbox, so the customer is never sent the link."""
    env.install("app-settings", "app-orders", "app-email")
    env.setting("portal.base_url", "https://shop.example.test")
    env.enable_handlers()
    assert object_handlers.get_handlers("orders.record.created") == [
        "system_order_email", "system_order_portal_link"]

    status, body = env.http("POST", "/collections/orders/records", {
        "id": "o1", "doc_type": "sale", "number": "SO-1", "customer_name": "Ada",
        "customer_email": "ada@example.test", "status": "confirmed",
        "order_date": "2026-07-01", "owner_id": "shop"})
    assert status == 201, body
    status, body = env.http("PUT", "/collections/orders/records/o1",
                            {"notes": "Customer rang to check the address."})
    assert status == 200, body

    token = env.get("orders", "o1")["portal_token"]
    assert token, "system_order_portal_link did not mint a token"
    mails = [mail for mail in env.rows("email_outbox")
             if mail["to"] == "ada@example.test"]
    assert [mail["subject"] for mail in mails] == ["Your order SO-1 is confirmed"]
    link = f"https://shop.example.test/orders/track/{token}"
    expect(link in mails[0]["text_body"], True,
           f"the confirmation email contains the tracking link {link}")


# ===========================================================================
# Expenses reach the books, and leave them (M9)
# ===========================================================================

def _expense_books(env):
    _finance(env)
    for key, value in (("expenses.journal.expense_account", "acct-rent"),
                       ("expenses.journal.paid_account", "acct-cash"),
                       ("expenses.journal.reimbursable_account", "acct-reimb")):
        env.setting(key, value)
    env.create("expenses", {
        "id": "e1", "description": "Flight to Leeds", "incurred_on": "2026-05-01",
        "amount_cents": "30000", "status": "submitted", "paid_by": "company",
        "owner_id": "u1"})
    env.enable_handlers()


def _set_expense_status(env, status):
    code, body = env.http("PUT", "/collections/expenses/records/e1",
                          {"status": status})
    assert code == 200, body
    assert env.get("expenses", "e1")["status"] == status


def _net_expense_on_the_books(env):
    posted = {journal["id"] for journal in env.rows("fin_journals")
              if journal["status"] == "posted"}
    return sum(int(line["debit_cents"] or 0) - int(line["credit_cents"] or 0)
               for line in env.rows("fin_journal_lines")
               if line["journal_id"] in posted and line["account_id"] == "acct-rent")


def test_m9_rejecting_an_approved_expense_takes_it_back_off_the_books(env):
    """approved -> rejected is a declared transition on expenses.status.
    Both moves are real PUTs with handlers on."""
    _expense_books(env)
    _set_expense_status(env, "approved")
    assert _net_expense_on_the_books(env) == 30000

    _set_expense_status(env, "rejected")
    expect(_net_expense_on_the_books(env), 0,
           "net posted expense for a rejected expense (cents)")


def test_m9_reapproving_a_corrected_expense_books_the_corrected_amount(env):
    """rejected -> draft -> (amount corrected 30000 -> 12000) -> submitted
    -> approved. The owner's own moves are guarded transitions, written at
    storage level and dispatched by the server's dispatcher; both approvals
    and the rejection are real PUTs."""
    _expense_books(env)
    _set_expense_status(env, "approved")
    _set_expense_status(env, "rejected")
    for changes in ({"status": "draft"}, {"amount_cents": "12000"},
                    {"status": "submitted"}):
        env.update("expenses", "e1", changes, actor="u1")
        env.dispatch("expenses", "e1", "update")
    _set_expense_status(env, "approved")
    assert env.get("expenses", "e1")["amount_cents"] == "12000"

    expect(_net_expense_on_the_books(env), 12000,
           "net posted expense for an expense approved at 12000 cents")


# ===========================================================================
# The period biller and the usage fold (M10, M11)
# ===========================================================================

def _billing(env):
    env.install(*BILLING_PACKAGES)
    _plan(env, "plan-pro")


def _plan(env, plan_id):
    env.create("billing_plans", {
        "id": plan_id, "name": "Pro", "code": plan_id, "period": "month",
        "base_minor": "4900", "is_active": "true", "owner_id": "dan"})


def _subscribe(env, subscription_id, plan_id="plan-pro",
               start="2026-06-01", end="2026-06-30"):
    env.create("subscriptions", {
        "id": subscription_id, "customer_name": "Acme Ltd",
        "customer_email": "a@acme.test", "plan_id": plan_id,
        "billing_mode": "subscription", "status": "active",
        "current_period_start": start, "current_period_end": end,
        "owner_id": "dan"})


def _period(env, subscription_id):
    row = env.get("subscriptions", subscription_id)
    return row["current_period_start"], row["current_period_end"]


def _subscription_invoices(env, subscription_id):
    return [(invoice["number"], int(invoice["total_cents"]))
            for invoice in env.rows("invoices")
            if invoice["number"].startswith(f"SUB-{subscription_id[:8]}-")]


def test_m10_the_biller_bills_a_closed_period_once_and_a_rerun_is_a_no_op(env):
    """The control for everything below: a healthy pass raises one 49.00
    invoice for June and advances; running it again raises nothing."""
    _billing(env)
    _subscribe(env, "sub-a")
    first = env.run("system_billing_runner", today="2026-07-01")
    assert (first["invoiced"], first["advanced"]) == (1, 1)
    assert _period(env, "sub-a") == ("2026-06-30", "2026-07-30")
    again = env.run("system_billing_runner", today="2026-07-01")
    assert (again["invoiced"], again["advanced"]) == (0, 0)
    assert _subscription_invoices(env, "sub-a") == [("SUB-sub-a-2026-06", 4900)]


def test_m10_an_unreadable_plan_does_not_consume_the_billing_period(env):
    _billing(env)
    _subscribe(env, "sub-a")
    with _unreadable(env.monkeypatch, "billing_plans"):
        during = env.run("system_billing_runner", today="2026-07-01")
    # The unreadable pass used to answer "nothing to bill for this period"
    # (and advance); now it says it could not look and leaves June open.
    assert during["results"] == [
        {"subscription": "sub-a",
         "error": "billing_plans unreadable; period left open for the next pass",
         "retry": True}]
    assert _period(env, "sub-a") == ("2026-06-01", "2026-06-30")

    env.run("system_billing_runner", today="2026-07-01")
    expect(_subscription_invoices(env, "sub-a"), [("SUB-sub-a-2026-06", 4900)],
           "June invoices once the plan was readable again (subscription "
           f"period is now {_period(env, 'sub-a')})")


def test_m10_a_deleted_plan_does_not_consume_the_billing_period(env):
    """REFUTED for the deleted-plan case when found: the period was NOT
    consumed, but only because the schema rejected the biller's own
    advancing update (subscriptions.plan_id is a relation), and that
    rejection aborted the whole pass. Since the M10 fix the biller itself
    refuses to advance a subscription whose plan is gone and reports it,
    so the pass completes and the subscription stays on June."""
    _billing(env)
    _subscribe(env, "sub-a")
    status, body = env.http("DELETE", "/collections/billing_plans/records/plan-pro")
    assert status == 200, body

    result = env.execute("system_billing_runner", today="2026-07-01")
    assert result.ok, result.error
    assert result.result["results"] == [{
        "subscription": "sub-a",
        "error": "plan 'plan-pro' not found; period left open until the "
                 "subscription names a plan that exists"}]
    assert _period(env, "sub-a") == ("2026-06-01", "2026-06-30")
    assert env.rows("invoices") == []


def test_m10_one_subscription_with_a_deleted_plan_does_not_stop_the_others_being_billed(env):
    _billing(env)
    _plan(env, "plan-old")
    _subscribe(env, "sub-a", plan_id="plan-old")
    _subscribe(env, "sub-b")
    object_records.delete_collection_record(
        "billing_plans", "plan-old", base_dir=env.data_dir)

    result = env.execute("system_billing_runner", today="2026-07-01")
    if not result.ok:
        assert ("Record field 'plan_id' references a missing record: "
                "billing_plans/plan-old") in result.error.message
    expect(_subscription_invoices(env, "sub-b"), [("SUB-sub-b-2026-06", 4900)],
           "June invoices for the healthy subscription behind the broken one "
           f"(pass ok={result.ok})")


def test_m10_unreadable_invoices_are_not_read_as_already_invoiced(env):
    """"Cannot tell -> do not risk a second invoice" is the right instinct
    for the invoice. It is the wrong one for the period: advancing past a
    month on the strength of "I could not look" loses that month's 49.00."""
    _billing(env)
    _subscribe(env, "sub-a")
    with _unreadable(env.monkeypatch, "invoices"):
        during = env.run("system_billing_runner", today="2026-07-01")
    # The unreadable pass used to answer "already invoiced" (and advance);
    # now it says it could not look and leaves June open.
    assert during["results"] == [
        {"subscription": "sub-a",
         "error": "invoices unreadable; not risking a second invoice, "
                  "period left open for the next pass",
         "marker": "subscriptions/sub-a:2026-06-01", "retry": True}]
    assert _period(env, "sub-a") == ("2026-06-01", "2026-06-30")
    assert env.rows("invoices") == []

    env.run("system_billing_runner", today="2026-07-01")
    expect(_subscription_invoices(env, "sub-a"), [("SUB-sub-a-2026-06", 4900)],
           "June invoices once the invoices collection was readable again "
           f"(subscription period is now {_period(env, 'sub-a')})")


def test_m10_editing_an_invoice_note_does_not_allow_the_period_to_be_billed_twice(env):
    """The docstring's promise is "a biller that runs twice, or is re-run
    after a crash, cannot double-bill". The crash is staged by putting the
    subscription back on the period it had already invoiced (the invoice
    was written, the advance was not). With the note untouched the re-run
    is a no-op; after an ordinary PUT replaces the note it is a second bill."""
    _billing(env)
    _subscribe(env, "sub-a")
    env.run("system_billing_runner", today="2026-07-01")
    assert _subscription_invoices(env, "sub-a") == [("SUB-sub-a-2026-06", 4900)]
    invoice = env.rows("invoices")[0]
    assert invoice["notes"] == (
        "Generated by system_billing_runner [subscriptions/sub-a:2026-06-01]")

    def rerun_june():
        env.update("subscriptions", "sub-a", {
            "current_period_start": "2026-06-01",
            "current_period_end": "2026-06-30"})
        return env.run("system_billing_runner", today="2026-07-01")

    assert rerun_june()["invoiced"] == 0
    assert _subscription_invoices(env, "sub-a") == [("SUB-sub-a-2026-06", 4900)]

    status, body = env.http("PUT", f"/collections/invoices/records/{invoice['id']}",
                            {"notes": "Thanks for your business. Net 14."})
    assert status == 200, body
    rerun_june()
    expect(_subscription_invoices(env, "sub-a"), [("SUB-sub-a-2026-06", 4900)],
           "invoices for June after the first one's note was edited and the "
           "period re-run")


def _usage_event(env, event_id, quantity, occurred_at, subscription_id="sub-u"):
    env.create("usage_events", {
        "id": event_id, "event_id": event_id, "subscription_id": subscription_id,
        "metric": "api_calls", "quantity": str(quantity),
        "occurred_at": occurred_at, "owner_id": "dan"})


def _usage_summaries(env):
    return sorted((row["period_start"], row["period_end"], row["quantity"],
                   row["event_count"]) for row in env.rows("usage_summaries"))


def test_m11_a_crash_between_the_summary_write_and_the_rated_marks_does_not_double_count(env):
    """The docstring claims "a re-run after a crash adds nothing twice".
    The crash is one OSError on the first `rated=true` write, after the
    summary has already been written."""
    _billing(env)
    _subscribe(env, "sub-u", start="2026-07-01", end="2026-07-31")
    _usage_event(env, "e1", 7, "2026-07-04T10:00:00Z")
    _usage_event(env, "e2", 9, "2026-07-04T11:00:00Z")

    original = object_records.update_collection_record
    state = {"crashed": False}

    def killed_once(collection, *args, **kwargs):
        if collection == "usage_events" and not state["crashed"]:
            state["crashed"] = True
            raise OSError("process killed")
        return original(collection, *args, **kwargs)

    with env.monkeypatch.context() as patcher:
        patcher.setattr(object_records, "update_collection_record", killed_once)
        crashed = env.execute("system_usage_rollup", today="2026-07-05")
    assert not crashed.ok and "OSError: process killed" in crashed.error.message
    assert _usage_summaries(env) == [("2026-07-01", "2026-07-31", "16", "2")]
    assert [event["rated"] for event in env.rows("usage_events")] == ["false", "false"]

    env.run("system_usage_rollup", today="2026-07-05")
    expect(_usage_summaries(env), [("2026-07-01", "2026-07-31", "16", "2")],
           "usage summaries for 7 + 9 calls after a crashed pass and a clean re-run")


def test_m11_a_crash_then_the_period_closing_before_the_rerun_still_counts_once(env):
    """The same crash, but the biller runs before the next fold: it bills
    July from the summary that already counted the two unmarked events and
    advances to August. The re-run then finds the events still unrated in
    August's period -- and must not count them again there, because the
    July summary (now invoiced) already holds them."""
    _billing(env)
    _subscribe(env, "sub-u", start="2026-07-01", end="2026-07-31")
    _usage_event(env, "e1", 7, "2026-07-04T10:00:00Z")
    _usage_event(env, "e2", 9, "2026-07-04T11:00:00Z")

    original = object_records.update_collection_record
    state = {"crashed": False}

    def killed_once(collection, *args, **kwargs):
        if collection == "usage_events" and not state["crashed"]:
            state["crashed"] = True
            raise OSError("process killed")
        return original(collection, *args, **kwargs)

    with env.monkeypatch.context() as patcher:
        patcher.setattr(object_records, "update_collection_record", killed_once)
        assert not env.execute("system_usage_rollup", today="2026-07-05").ok
    billed = env.run("system_billing_runner", today="2026-07-31")
    assert billed["advanced"] == 1
    assert _period(env, "sub-u") == ("2026-07-31", "2026-08-31")

    env.run("system_usage_rollup", today="2026-08-01")
    assert [event["rated"] for event in env.rows("usage_events")] == ["true", "true"]
    expect(sorted((row[0], row[2], row[3]) for row in _usage_summaries(env)
                  if row[2] != "0"),
           [("2026-07-01", "16", "2")],
           "non-empty usage summaries after a crash, a period close and a re-run")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING M11: usage_rollup buckets an event by the subscription's CURRENT period at fold time, not by occurred_at, so June usage folded after the period advanced is counted (and rated against the allowance) in July, see config-inventory/handlers.md")
def test_m11_usage_is_bucketed_by_when_it_occurred_not_by_the_current_period(env):
    """100 calls happened on 29 June; the subscription's period then rolled
    to July before the fold ran. The module docstring describes exactly
    this behaviour, so whether to change it is an owner decision -- but the
    July bucket claiming June's usage moves overage between periods, which
    changes what a customer with an included allowance is charged."""
    _billing(env)
    _subscribe(env, "sub-u", start="2026-07-01", end="2026-07-31")
    _usage_event(env, "june", 100, "2026-06-29T23:00:00Z")
    _usage_event(env, "july", 5, "2026-07-02T10:00:00Z")

    folded = env.run("system_usage_rollup", today="2026-07-03")
    assert folded["events_folded"] == 2
    july = [row for row in _usage_summaries(env) if row[0] == "2026-07-01"]
    expect(july, [("2026-07-01", "2026-07-31", "5", "1")],
           "the July usage bucket after folding one June and one July event")


# ===========================================================================
# The Stripe webhook (M6)
# ===========================================================================

STRIPE_WEBHOOK_SECRET = "whsec_findings_test"


def _no_network(*args, **kwargs):
    raise AssertionError("a test tried to open a network connection")


def _stripe(env):
    # Nothing on the webhook path calls out, and it must stay that way in
    # a test: every route to a socket is stubbed BEFORE the object runs.
    env.monkeypatch.setattr(object_stripe, "_default_transport", _no_network)
    env.monkeypatch.setattr(urllib.request.OpenerDirector, "open", _no_network)
    env.monkeypatch.setattr(socket.socket, "connect", _no_network)
    env.install("app-settings", "app-invoices", "app-payments")
    env.monkeypatch.setenv("DBBASIC_STRIPE_SECRET_KEY", "sk_test_findings")
    env.monkeypatch.setenv("DBBASIC_STRIPE_WEBHOOK_SECRET", STRIPE_WEBHOOK_SECRET)
    env.create("invoices", {
        "id": "inv-1", "number": "INV-1", "customer_name": "Grace Ltd",
        "status": "sent", "currency": "USD", "issue_date": "2026-07-01",
        "due_date": "2026-07-31", "subtotal_cents": "250000",
        "total_cents": "250000", "owner_id": "dan"})


def _stripe_event(env, event_id, *, amount=250000, **session_fields):
    """Hand one locally signed checkout.session.completed to the webhook
    object, exactly as the raw-body endpoint would. No network anywhere."""
    session = {"id": "cs_1", "amount_total": amount,
               "metadata": {"invoice_id": "inv-1"}}
    session.update(session_fields)
    raw = json.dumps({"id": event_id, "type": "checkout.session.completed",
                      "created": 1785000000,
                      "data": {"object": session}}).encode()
    stamp = int(time.time())
    mac = hmac.new(STRIPE_WEBHOOK_SECRET.encode(), f"{stamp}.".encode() + raw,
                   hashlib.sha256).hexdigest()
    return env.run("webhook_stripe", _raw_body=raw.decode(),
                   _headers={"stripe-signature": f"t={stamp},v1={mac}"})


def _stripe_payments(env):
    return [(row["amount_cents"], row["status"], row["reference"])
            for row in env.rows("payments")]


def test_m6_a_paid_usd_session_records_one_payment(env):
    """The control: the staged event is a valid one, so the three xfails
    below fail for the field they vary and not for the signature."""
    _stripe(env)
    result = _stripe_event(env, "evt_ok", payment_status="paid", currency="usd")
    assert result["status"] == 200 and result["amount_cents"] == 250000
    assert _stripe_payments(env) == [("250000", "received", "evt_ok cs_1")]
    assert _stripe_event(env, "evt_ok", payment_status="paid")["duplicate"] == "evt_ok"
    assert len(env.rows("payments")) == 1


def test_m6_unreadable_payments_do_not_acknowledge_the_event_as_a_duplicate(env):
    """The webhook's own contract: 2xx for handled and deliberately ignored
    events, because anything else makes Stripe redeliver. An event it could
    not check is neither -- it needs the redelivery."""
    _stripe(env)
    with _unreadable(env.monkeypatch, "payments"):
        result = _stripe_event(env, "evt_1", payment_status="paid", currency="usd")
    assert env.rows("payments") == []
    if 200 <= result["status"] < 300:
        reproduced("the webhook acknowledged an event it recorded nothing for: "
                   f"{result}")


def test_m6_an_unpaid_checkout_session_records_no_received_payment(env):
    """Stripe sends checkout.session.completed with payment_status "unpaid"
    for delayed methods (bank debits, vouchers); the money, if it ever
    arrives, is announced by checkout.session.async_payment_succeeded.
    Reachable only if such a method is enabled on the Stripe account."""
    _stripe(env)
    result = _stripe_event(env, "evt_2", payment_status="unpaid", currency="usd")
    assert result["status"] == 200
    expect(_stripe_payments(env), [],
           "payments recorded for a session whose payment_status is 'unpaid'")


def test_m6_a_session_in_another_currency_is_not_recorded_as_invoice_cents(env):
    _stripe(env)
    result = _stripe_event(env, "evt_3", amount=2500, payment_status="paid",
                           currency="jpy")
    assert result["status"] == 200
    assert env.get("invoices", "inv-1")["currency"] == "USD"
    expect(_stripe_payments(env), [],
           "payments recorded on a USD invoice for a JPY checkout session")


# ===========================================================================
# Formulas and rollups parse money as float (P1)
# ===========================================================================

@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING P1: formula operands are floats and `/` is true division, so an integer-cents formula stores a fractional value (1234 * 825 / 10000 is stored as '101.805'), see config-inventory/handlers.md")
def test_p1_an_integer_cents_formula_stores_a_whole_number_of_cents():
    """No shipped schema divides today, which is the only reason this has
    not been seen: the formula language has no way to write the floor/round
    every totals fold needs (doctrine #10). Floor gives 101, half-up 102;
    either is a decision, '101.805' is neither."""
    stored = object_computed.evaluate_formula(
        "amount_cents * rate_bps / 10000",
        {"amount_cents": "1234", "rate_bps": "825"})
    expect(stored in ("101", "102"), True,
           f"1234 * 825 / 10000 stored as a whole number of cents (got {stored!r})")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING P1: the shipped invoices formula balance_due_cents = total_cents - amount_paid_cents is evaluated in float, so a total of 2**53 + 1 is restated as 2**53 the moment the invoice is written, see config-inventory/handlers.md")
def test_p1_a_shipped_formula_keeps_every_digit_of_a_large_integer(env):
    """Out of reach for USD cents; in reach for any denomination with a
    large scale, and "Python ints are unbounded" is the stated reason for
    choosing integer minor units (logic-decisions #10)."""
    env.install("app-settings", "app-invoices", "app-payments")
    total = 2 ** 53 + 1
    _invoice(env, "inv-big", total=str(total))
    invoice = env.get("invoices", "inv-big")
    assert invoice["total_cents"] == "9007199254740993"
    expect(invoice["balance_due_cents"], "9007199254740993",
           "balance_due_cents of an unpaid invoice whose total is 2**53 + 1")


@pytest.mark.xfail(strict=True, raises=FindingReproduced,
                   reason="FINDING P1: rollup operands are parsed through float, so wallets.balance_minor loses the low digits of any amount above 2**53 (1 ETH + 1 wei reads as exactly 1 ETH), see config-inventory/handlers.md")
def test_p1_a_wallet_balance_rollup_is_exact_above_two_to_the_53(env):
    """ETH is a seeded denomination with scale 18, so one whole unit
    (10**18) is already past 2**53. The balance is derived, never stored
    by hand -- and the derivation is wrong from the first deposit."""
    env.install(*BILLING_PACKAGES)
    assert env.get("denominations", "den-eth")["scale"] == "18"
    env.create("wallets", {"id": "w1", "kind": "balance",
                           "denomination_id": "den-eth", "owner_id": "dan"})
    env.create("wallet_entries", {
        "id": "we1", "wallet_id": "w1", "amount_minor": str(10 ** 18 + 1),
        "kind": "topup", "reference": "deposit", "owner_id": "dan"})
    assert env.get("wallet_entries", "we1")["amount_minor"] == "1000000000000000001"
    expect(env.get("wallets", "w1")["balance_minor"], "1000000000000000001",
           "wallets.balance_minor after one entry of 10**18 + 1")


# ===========================================================================
# Platform facts that decide how much of the above is live
# ===========================================================================

SHIPPED_DEPLOY_FILES = (
    "scripts/install.sh", "scripts/one-click-install.sh",
    "scripts/docker-entrypoint.sh", "Dockerfile", "docker-compose.yml",
    "cloud-init.yaml", ".env.example",
)


def test_platform_fact_no_shipped_deploy_file_enables_handlers_or_change_dispatch(
        monkeypatch):
    """FACT (a), checked: both reaction layers are env opt-ins that default
    off (object_handlers.py:34,54-61; object_change_dispatch.py:77,92-106)
    and no deploy file this repository ships sets either flag -- install.sh
    writes its env file at :104-146 without them, one-click-install.sh sets
    only login/enforcement at :100-101. So on a stock install every HANDLES
    object above is inert: M1/M2/M18 cannot fire, and equally no invoice
    flips to paid, no journal composes and no stock moves (see the next
    test). The findings become live on a box whose operator set the flags
    by hand, which the Stripe webhook's docstring tells them to do.

    If this test fails because a deploy file now enables a flag, M1 and M2
    restate every web checkout on a default install: fix those first."""
    monkeypatch.delenv(object_handlers.HANDLERS_ENABLED_ENV, raising=False)
    monkeypatch.delenv(object_change_dispatch.ENABLE_ENV, raising=False)
    assert object_handlers.HANDLERS_ENABLED_ENV == "DBBASIC_ENABLE_EVENT_HANDLERS"
    assert object_change_dispatch.ENABLE_ENV == "DBBASIC_ENABLE_CHANGE_DISPATCH"
    assert object_handlers.handlers_enabled() is False
    assert object_change_dispatch.change_dispatch_enabled(base_dir=".") is False

    mentions = []
    for relative in SHIPPED_DEPLOY_FILES:
        text = (REPO_ROOT / relative).read_text()
        for flag in ("DBBASIC_ENABLE_EVENT_HANDLERS", "DBBASIC_ENABLE_CHANGE_DISPATCH"):
            if flag in text:
                mentions.append((relative, flag))
    assert mentions == []


def test_platform_fact_with_stock_flags_a_payment_in_full_leaves_the_invoice_sent(env):
    """The consequence of fact (a), characterised rather than judged: on the
    default flags a payment recorded over the API updates the derived
    balance (rollups and formulas run in the storage layer, no flag) but no
    handler runs, so the status never moves and the replay pass does nothing."""
    env.install("app-settings", "app-invoices", "app-payments")
    _invoice(env, "inv1")
    _pay_over_http(env, "pay1", "inv1", 2000)
    assert _paid_state(env, "inv1") == ("sent", 2000, 0)
    assert object_change_dispatch.dispatch_pending(
        base_dir=env.data_dir, roots=[env.object_root]) == {
        "processed": 0, "dispatched": 0, "skipped": 0, "errors": 0, "results": []}

    env.enable_handlers()
    _invoice(env, "inv2")
    _pay_over_http(env, "pay2", "inv2", 2000)
    assert _paid_state(env, "inv2") == ("paid", 2000, 0)


def _lifespan_startup_stderr(capsys):
    """Boot the ASGI app's lifespan once and return what it said on stderr."""
    async def boot():
        messages = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])

        async def receive():
            return next(messages)

        async def send(message):
            pass

        await object_server.app({"type": "lifespan"}, receive, send)

    capsys.readouterr()
    asyncio.run(boot())
    return capsys.readouterr().err


def test_platform_inert_handlers_are_named_at_boot_and_in_daemon_status(env, capsys):
    """event-handlers-off-on-a-stock-install, made visible. The flags keep
    their default (off) -- turning reactions on is the operator's call --
    but a box whose installed packages declare handlers that cannot run now
    says so by name: in the server's startup log and in /daemon/status
    (daemon.reactions), instead of an invoice that silently never flips."""
    env.install("app-settings", "app-invoices", "app-payments")
    assert object_handlers.handlers_enabled() is False
    assert object_change_dispatch.change_dispatch_enabled(base_dir=env.data_dir) is False

    reactions = object_daemon_status.reactions_status(
        base_dir=env.data_dir, object_roots=[env.object_root])
    assert reactions["status"] == "degraded"
    inert = next(p for p in reactions["problems"] if p["id"] == "handlers_inert")
    assert "system_invoice_status" in inert["impact"]
    assert "DBBASIC_ENABLE_CHANGE_DISPATCH" in inert["fix"]

    err = _lifespan_startup_stderr(capsys)
    assert "Reactions NOT RUNNING (handlers_inert)" in err
    assert "system_invoice_status" in err

    status, payload = env.http("GET", "/daemon/status")
    assert status == 200
    assert "handlers_inert" in [p["id"] for p in payload["daemon"]["reactions"]["problems"]]

    # app-invoices also installs cron schedules (invoice aging); whether
    # croniter is present is this machine's business, so it is set aside
    # here and pinned by the croniter tests below.
    def ids(**kwargs):
        return [p["id"] for p in object_daemon_status.reactions_status(
            base_dir=env.data_dir, object_roots=[env.object_root], **kwargs)["problems"]
            if p["id"] != "cron_needs_croniter"]

    # HTTP handlers on, replay off: storage-level writes still reach nothing.
    env.enable_handlers()
    assert ids() == ["storage_writes_unreacted", "daemon_not_running"]

    # Both on, but no daemon has run: the replay (and the schedules) never happen.
    env.monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    assert ids() == ["daemon_not_running"]

    # A live daemon heartbeat clears it; a stale one does not.
    object_daemon._last_beat = 0.0
    object_daemon._beat(env.data_dir)
    assert ids() == []
    later = int(time.time()) + object_daemon_status.DAEMON_STALE_AFTER_SECONDS + 5
    assert ids(now=later) == ["daemon_not_running"]


def test_platform_croniter_is_declared_where_a_stock_install_would_get_it():
    """FACT (b), checked: `dependencies = []` and the dev/test/server extras
    (pyproject.toml:36-52) never name croniter; scripts/install.sh:91 runs
    `pip install -e .[server]`; the Dockerfile installs uvicorn and
    websockets (:26-32). The 15 schedules packages declare are all cron."""
    text = (REPO_ROOT / "pyproject.toml").read_text()
    project = text.split("[project.urls]")[0]
    expect("croniter" in project, True,
           "pyproject.toml names croniter in dependencies or an extra")


def _scheduler_objects(tmp_path, monkeypatch):
    objects_dir = tmp_path / "objects"
    (objects_dir / "triggers").mkdir(parents=True)
    (objects_dir / "triggers" / "scheduler.py").write_text(
        "def POST(request):\n    return {'ok': True}\n")
    (objects_dir / "system").mkdir()
    marker = ("import os\n"
              "def _mark(name):\n"
              "    path = os.environ['DBBASIC_DATA_DIR'] + '/ran.txt'\n"
              "    with open(path, 'a') as handle:\n"
              "        handle.write(name + '\\n')\n")
    (objects_dir / "system" / "post_only.py").write_text(
        marker + "def POST(request):\n    _mark('post_only.POST')\n    return {'ok': True}\n")
    (objects_dir / "system" / "event_only.py").write_text(
        marker + "def EVENT(request):\n    _mark('event_only.EVENT')\n    return {'ok': True}\n")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_dir))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.delenv("DBBASIC_OVERRIDES_DIR", raising=False)
    return objects_dir, data_dir


def _scheduler_state(objects_dir):
    runtime = python_object_runtime.PythonObjectRuntime()
    scheduler = runtime.load_object(objects_dir / "triggers" / "scheduler.py")
    scheduler.state_manager.reload()
    return scheduler.state_manager


def test_platform_fact_without_croniter_a_cron_task_is_never_scheduled_and_never_runs(
        tmp_path, monkeypatch):
    """FACT (b), behaviour: with croniter absent (which is what a stock
    install has; it is absent from this test environment too)
    _calculate_next_run returns None for a cron task (object_daemon.py:
    246-251) and process_scheduler `continue`s past it. That part is
    still true -- the task cannot run without croniter. What changed is
    that it is no longer SILENT: the reason is recorded on the task, logged
    as an ERROR once per daemon process, and reported by /daemon/status
    (daemon.reactions, problem cron_needs_croniter). It used to leave no
    trace but one boot line."""
    objects_dir, data_dir = _scheduler_objects(tmp_path, monkeypatch)
    monkeypatch.setattr(object_daemon, "croniter", None)
    monkeypatch.setattr(object_daemon, "_REPORTED_UNSCHEDULABLE", set())
    import importlib.util
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a, **k: None if name == "croniter"
                        else real_find_spec(name, *a, **k))
    task = {"id": "aging", "object_id": "system_post_only", "method": "POST",
            "payload": {}, "schedule": "* * * * *", "type": "cron",
            "status": "active"}
    _scheduler_state(objects_dir).set("task_aging", json.dumps(task))

    assert object_daemon._calculate_next_run(task) is None
    object_daemon.process_scheduler(python_object_runtime.PythonObjectRuntime())

    after = json.loads(_scheduler_state(objects_dir).get("task_aging"))
    assert after.get("next_run") is None
    assert after.get("run_count", 0) == 0
    assert not (data_dir / "ran.txt").exists()
    assert "croniter is not installed" in after["error"]

    reactions = object_daemon_status.reactions_status(
        base_dir=data_dir, object_roots=[objects_dir])
    assert reactions["status"] == "degraded"
    problems = {problem["id"]: problem for problem in reactions["problems"]}
    assert "aging" in problems["cron_needs_croniter"]["impact"]
    assert "daemon_not_running" in problems


def test_platform_fact_the_scheduler_calls_the_tasks_method_which_defaults_to_post(
        tmp_path, monkeypatch):
    """FACT (c), checked: AGENTS.md section 3 says "the change dispatcher
    and the scheduler call EVENT". The change dispatcher does
    (object_change_dispatch.py:246, object_server.py:13385). The scheduler
    does not: it calls task.get('method', 'POST') (object_daemon.py:169),
    and a manifest schedule's method defaults to POST
    (object_packages.py:994). An EVENT-only object on a schedule is the one
    that silently never runs; a POST-only one is fine."""
    objects_dir, data_dir = _scheduler_objects(tmp_path, monkeypatch)
    state = _scheduler_state(objects_dir)
    for name in ("post_only", "event_only"):
        state.set(f"task_{name}", json.dumps({
            "id": name, "object_id": f"system_{name}", "payload": {},
            "schedule": "2020-01-01T00:00:00+00:00", "type": "onetime",
            "status": "active"}))          # no "method": the default applies

    object_daemon.process_scheduler(python_object_runtime.PythonObjectRuntime())

    assert (data_dir / "ran.txt").read_text() == "post_only.POST\n"
    for name in ("post_only", "event_only"):
        task = json.loads(_scheduler_state(objects_dir).get(f"task_{name}"))
        assert (task["status"], task["run_count"]) == ("completed", 1)


def test_platform_fact_every_shipped_schedule_targets_an_object_that_defines_its_method():
    """The reassuring half of fact (c): the doc is wrong but nothing is
    broken by it. Every schedule a package declares names an object in the
    same package that defines the method the scheduler will call (POST for
    every one; none declares another)."""
    checked = []
    for manifest_path in sorted(PACKAGES_ROOT.glob("*/dbbasic-package.json")):
        manifest = json.loads(manifest_path.read_text())
        for schedule in manifest.get("schedules", []):
            method = (schedule.get("method") or "POST").upper()
            category, name = schedule["object_id"].split("_", 1)
            source = manifest_path.parent / "objects" / category / f"{name}.py"
            assert source.is_file(), (schedule["id"], source)
            defined = set()
            for node in ast.parse(source.read_text()).body:
                if isinstance(node, ast.FunctionDef):
                    defined.add(node.name)
                elif isinstance(node, ast.Assign):
                    defined.update(target.id for target in node.targets
                                   if isinstance(target, ast.Name))
            assert method in defined, (schedule["id"], schedule["object_id"], method)
            checked.append((schedule["id"], method))
    assert len(checked) >= 15   # a pin on a pure addition is a test bug
    assert {method for _, method in checked} == {"POST"}
