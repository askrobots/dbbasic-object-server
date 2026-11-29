"""The overpayment ceiling and the refundable headroom hold for EVERY writer.

tests/test_money_gates_ceiling_races.py closed overlapping writes that both
come through the hooks. What it left open (bug report 2026-11-29 07:22,
"Still racy after the fix") is reproduced here, each case against the real
packages:

  * a payment written BELOW the hook -- the Stripe webhook, checkout's
    gift-card payment, any storage-level create -- landing while a hooked
    payment is between its hook and its write, or racing it;
  * an admin's edit of an amount, or an admin's delete, overlapping another
    writer;
  * an input of the ceiling that lives in ANOTHER collection moving while a
    payment or refund is in flight: an invoice line lowered, a payment
    bounced.

The claim every test makes is the invariant, read back from the files: at
no point does a payment land on more than its invoice is worth at the
moment it lands, nor a refund on more than is left of its payment. Each was
run against the tree before the locked checks existed (246b3e5) and seen to
fail on that assertion; the numbers are in each docstring.

How the races are driven is the same as in the sibling file: a write is
paused at the exact point between its hook and object_records (patched
entry), the other writer runs on its own thread and is joined, then the
first write continues. A mechanism that holds a lock across hook and write
would make the second writer wait for the first, not deadlock the test.
Real threads behind a barrier and real processes with no choreography give
the same claim without any patching.

Stripe is never called: the webhook only verifies a signature and writes,
DBBASIC_STRIPE_API_BASE points at a closed local port regardless, and the
events are signed here with a test secret.
"""

import hashlib
import hmac
import json
import subprocess
import sys
import threading
import time

import object_execution
import object_records
import python_object_runtime
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    PACKAGES, REPO_ROOT, fresh_handler_index, must, net_received, ok, pay, payments_site, refund,
)

RUNTIME = python_object_runtime.PythonObjectRuntime()
SECRET = "whsec_locked_ceiling_test"


# --- helpers ---------------------------------------------------------------------


def overlap(monkeypatch, entry, collection, first, between):
    """Run `first()`; when it reaches object_records.<entry> for
    `collection`, run `between()` to completion on another thread, then let
    `first` continue. Returns (first's result, between's result)."""
    real = getattr(object_records, entry)
    state = {"armed": True, "between": None, "thread": None, "error": None}

    def run_between():
        try:
            state["between"] = between()
        except Exception as exc:  # noqa: BLE001 -- reported below
            state["error"] = exc

    def patched(name, *args, **kwargs):
        if name == collection and state["armed"]:
            state["armed"] = False
            worker = threading.Thread(target=run_between)
            state["thread"] = worker
            worker.start()
            worker.join(timeout=20)
        return real(name, *args, **kwargs)

    monkeypatch.setattr(object_records, entry, patched)
    try:
        first_result = first()
        must(state["thread"] is not None, f"the first write never reached {entry}: no overlap")
        state["thread"].join(timeout=20)
    finally:
        monkeypatch.setattr(object_records, entry, real)
    must(state["error"] is None, f"the overlapping writer failed: {state['error']!r}")
    return first_result, state["between"]


def storage_payment(site, payment_id, amount, *, invoice_id="inv1", actor="webhook_stripe"):
    """A payment written the way the trusted writers write one: straight to
    object_records, no hook. Returns "landed" or "refused"."""
    try:
        object_records.create_collection_record(
            "payments",
            {"id": payment_id, "invoice_id": invoice_id, "amount_cents": str(amount),
             "method": "card", "received_on": "2026-07-24", "status": "received",
             "reference": f"evt_{payment_id}", "owner_id": "ann"},
            base_dir=site.data, actor=actor)
    except Exception:  # noqa: BLE001 -- any refusal; the ledger is what is asserted
        return "refused"
    return "landed"


def refunded_against(site, payment_id):
    return sum(int(row["amount_cents"]) for row in site.rows("refunds", payment_id=payment_id))


def invoice_ceiling(site, invoice_id="inv1"):
    """What the invoice is worth now, by the hook's own definition."""
    hook = load_hook("payments")
    invoice = site.get("invoices", invoice_id)
    ceiling, refusal = hook._invoice_ceiling(invoice, str(site.data))
    must(refusal is None, f"the ceiling cannot be computed: {refusal}")
    return ceiling


def load_hook(name):
    import importlib.util
    path = PACKAGES / "app-payments" / "objects" / "hook" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"locked_ceiling_hook_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def hook_create(hook, collection, record):
    return hook.BEFORE_WRITE({"action": "create", "collection": collection, "record": record,
                              "existing": None, "changes": record,
                              "subject": {"user_id": "ann", "roles": []}})


def signed(payload, when=None):
    ts = when if when is not None else int(time.time())
    mac = hmac.new(SECRET.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={mac}"


def stripe_event(event_id, amount, invoice_id="inv1"):
    return json.dumps({
        "id": event_id, "type": "checkout.session.completed", "created": 1785000000,
        "data": {"object": {"id": f"cs_{event_id}", "amount_total": amount,
                            "payment_status": "paid", "currency": "usd",
                            "metadata": {"invoice_id": invoice_id}}},
    }).encode()


def stripe_site(tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_STRIPE_SECRET_KEY", "sk_test_locked_ceiling")
    monkeypatch.setenv("DBBASIC_STRIPE_WEBHOOK_SECRET", SECRET)
    monkeypatch.setenv("DBBASIC_STRIPE_API_BASE", "http://127.0.0.1:9")   # nothing listens
    must(site.get("invoices", "inv1").get("currency") == "USD", "invoice currency is not USD")
    return site


def deliver(site, event_id, amount):
    raw = stripe_event(event_id, amount)
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "webhook_stripe", method="POST",
            payload={"_raw_body": raw.decode(), "_headers": {"stripe-signature": signed(raw)}}),
        roots=[site.root]).result


# --- a writer below the hook, racing a hooked one ----------------------------------


def test_a_stripe_payment_landing_inside_an_http_payment_cannot_overpay(tmp_path, monkeypatch):
    """A 10000 invoice. An HTTP payment of 6000 passes its hook; before its
    write, the real Stripe webhook records 6000 for the same invoice.

    Before: both landed -- the webhook's row carries no sequence number, so
    the HTTP payment's number was still free -- and 12000 was received."""
    site = stripe_site(tmp_path, monkeypatch)

    http, webhook = overlap(monkeypatch, "create_collection_record", "payments",
                            lambda: pay(site, "p-http", 6000),
                            lambda: deliver(site, "evt_a", 6000))

    assert webhook["status"] == 200 and webhook.get("payment_id"), webhook
    assert net_received(site) <= 10000, f"{net_received(site)} received against 10000"
    assert http[0] == 409, http
    assert "remaining balance of 4000" in http[1]["error"], http


def test_a_stripe_payment_over_the_ceiling_is_not_recorded_and_is_not_acknowledged(
        tmp_path, monkeypatch):
    """The webhook records money that has already moved, so refusing it
    must not lose it: the event is answered non-2xx (Stripe redelivers it
    and shows the endpoint failing) and says a person has to look.

    Before: it was recorded, and 15000 stood against a 10000 invoice."""
    site = stripe_site(tmp_path, monkeypatch)
    ok(pay(site, "p-first", 9000), "the first payment")

    result = deliver(site, "evt_over", 6000)

    assert net_received(site) == 9000, f"{net_received(site)} received against 10000"
    assert result["status"] == 409, result
    assert result.get("needs_attention"), result
    # A redelivery after a person makes room is recorded normally.
    ok(site.put("payments", "p-first", "ann", {"status": "bounced"}), "the first one bounced")
    again = deliver(site, "evt_over", 6000)
    assert again["status"] == 200 and again.get("payment_id"), again
    assert net_received(site) == 6000


def test_threads_mixing_hooked_and_storage_level_payments_never_overpay(tmp_path, monkeypatch):
    """Six hooked writers (hook, barrier, write) and six storage-level
    writers (barrier, write) each pay 3000 on one 10000 invoice. Every hook
    answered on an empty ledger.

    Before: exactly one hooked payment landed (the sequence) and all six
    storage-level ones did: 21000 received against 10000."""
    site = payments_site(tmp_path, monkeypatch)
    hook = load_hook("payments")
    writers = 12
    go = threading.Barrier(writers)
    outcomes = []

    def hooked(n):
        record = {"id": f"h{n}", "invoice_id": "inv1", "amount_cents": "3000",
                  "received_on": "2026-07-24", "status": "received", "owner_id": "ann"}
        verdict = hook_create(hook, "payments", record) or {}
        go.wait(timeout=30)
        if verdict.get("error"):
            return "refused by the hook"
        try:
            object_records.create_collection_record("payments", verdict.get("record", record),
                                                    base_dir=site.data, actor="ann")
        except Exception:  # noqa: BLE001
            return "refused"
        return "landed"

    def below(n):
        go.wait(timeout=30)
        return storage_payment(site, f"s{n}", 3000)

    threads = [threading.Thread(target=lambda n=n: outcomes.append((hooked if n % 2 else below)(n)))
               for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert len(outcomes) == writers, outcomes
    assert net_received(site) <= 10000, f"{net_received(site)} received against 10000"
    assert outcomes.count("landed") == 3, outcomes          # 3 x 3000 fits, a fourth does not


_MIXED_PAYER = """\
import importlib.util, os, random, sys, time
from pathlib import Path
repo, data_dir, who, tries, barrier, mode = (sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]),
                                             Path(sys.argv[5]), sys.argv[6])
sys.path.insert(0, repo)
os.environ["DBBASIC_DATA_DIR"] = data_dir
os.environ["DBBASIC_OBJECTS_DIR"] = sys.argv[7]
import object_records
spec = importlib.util.spec_from_file_location("payer_hook", Path(repo) / "packages/app-payments/objects/hook/payments.py")
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)
random.seed(who)
while not barrier.exists():
    time.sleep(0.001)
landed = 0
for n in range(tries):
    amount = random.choice((700, 1300, 2100))
    record = {"id": f"{who}-{n}", "invoice_id": "inv1", "amount_cents": str(amount), "method": "card",
              "received_on": "2026-07-24", "status": "received", "owner_id": "ann"}
    for retry in range(200):
        if mode == "hooked":
            verdict = hook.BEFORE_WRITE({"action": "create", "collection": "payments", "record": record,
                                         "existing": None, "changes": record,
                                         "subject": {"user_id": "ann", "roles": []}}) or {}
            if verdict.get("error"):
                break                       # over the ceiling as of this read
            candidate = verdict.get("record", record)
        else:
            candidate = record              # the webhook's shape: no hook at all
        try:
            object_records.create_collection_record("payments", candidate, base_dir=data_dir, actor=who)
            landed += amount
            break
        except object_records.UniqueConstraintError:
            continue                        # the ledger moved since our read: read again
        except Exception:
            break                           # refused for what it is
print(landed)
"""


def test_processes_mixing_hooked_and_storage_level_payments_never_overpay(tmp_path, monkeypatch):
    """Three processes pay through the hook, three write like the webhook,
    fifteen payments each against one 10000 invoice, no choreography.

    Before: 62500 received against 10000 (the storage-level writers were
    never checked at all)."""
    site = payments_site(tmp_path, monkeypatch)
    script = tmp_path / "_mixed_payer.py"
    script.write_text(_MIXED_PAYER)
    barrier = tmp_path / "go"
    running = [
        subprocess.Popen(
            [sys.executable, str(script), str(REPO_ROOT), str(site.data), f"w{p}", "15",
             str(barrier), "hooked" if p % 2 else "below", str(site.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for p in range(6)
    ]
    time.sleep(0.5)
    barrier.write_text("go")
    claimed = 0
    for process in running:
        out, err = process.communicate(timeout=180)
        assert process.returncode == 0, err
        claimed += int(out.strip())

    object_records._RECORDS_CACHE.clear()
    rows = site.rows("payments", invoice_id="inv1")
    received = sum(int(row["amount_cents"]) for row in rows)
    assert received == claimed, "a process believed a payment landed that is not on file"
    assert received <= 10000, f"{received} received against a 10000 invoice"
    assert len(rows) >= 5, f"only {len(rows)} payments landed: the race was not exercised"
    if received < 10000:
        assert storage_payment(site, "the-rest", 10000 - received) == "landed"
    assert storage_payment(site, "one-more", 1) == "refused"


# --- the ceiling's inputs in other collections ----------------------------------------


def test_an_invoice_line_lowered_while_a_payment_is_in_flight(tmp_path, monkeypatch):
    """A 10000 invoice (one line). An HTTP payment of 10000 passes its hook;
    before its write the line is cut to 4000 (and the total restamped).

    Before: the payment landed on an invoice worth 4000."""
    site = payments_site(tmp_path, monkeypatch)

    paid, cut = overlap(monkeypatch, "create_collection_record", "payments",
                        lambda: pay(site, "p1", 10000),
                        lambda: site.put("invoice_lines", "l1", "ann", {"unit_price_cents": "4000"}))

    must(cut[0] == 200, f"the line was not lowered: {cut}")
    assert invoice_ceiling(site) == 4000
    assert net_received(site) <= 4000, f"{net_received(site)} received on an invoice worth 4000"
    assert paid[0] == 409, paid


def test_an_invoice_line_lowered_while_a_storage_level_payment_is_in_flight(tmp_path, monkeypatch):
    """The same with a writer that has no hook at all: the check runs where
    the write lands, so what it sees is the invoice as it is then."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.put("invoice_lines", "l1", "ann", {"unit_price_cents": "4000"}), "line lowered")

    assert storage_payment(site, "s1", 10000) == "refused"
    assert storage_payment(site, "s2", 4000) == "landed"
    assert net_received(site) == 4000


def test_a_payment_bounced_while_a_refund_of_it_is_in_flight(tmp_path, monkeypatch):
    """A 10000 payment. A refund of 3000 passes its hook; before its write
    the payment is bounced (what resolve_bank_line's nsf does: a storage
    update of status).

    Before: the refund landed against a bounced payment -- money sent back
    that never arrived."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")

    def bounce():
        return object_records.update_collection_record(
            "payments", "p1", {"status": "bounced"}, base_dir=site.data, actor="action_resolve_bank_line")

    refunded, _ = overlap(monkeypatch, "create_collection_record", "refunds",
                          lambda: refund(site, "r1", "p1", 3000), bounce)

    assert site.get("payments", "p1")["status"] == "bounced"
    assert refunded_against(site, "p1") == 0, "a bounced payment was refunded"
    assert refunded[0] == 409, refunded


def test_a_refund_written_below_the_hook_inside_an_http_refund(tmp_path, monkeypatch):
    """A 10000 payment. An HTTP refund of 6000 passes its hook; before its
    write a storage-level refund of 6000 (no hook, so no number) lands.

    Before: both landed, 12000 refunded on 10000."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")

    def below():
        try:
            object_records.create_collection_record(
                "refunds", {"id": "r-below", "payment_id": "p1", "invoice_id": "inv1",
                            "amount_cents": "6000", "refunded_on": "2026-07-25", "owner_id": "ann"},
                base_dir=site.data, actor="some_action")
        except Exception:  # noqa: BLE001
            return "refused"
        return "landed"

    http, storage = overlap(monkeypatch, "create_collection_record", "refunds",
                            lambda: refund(site, "r-http", "p1", 6000), below)

    assert storage == "landed"
    assert refunded_against(site, "p1") <= 10000, f"{refunded_against(site, 'p1')} refunded on 10000"
    assert http[0] == 409, http


def test_a_storage_level_refund_cannot_exceed_its_payment_or_name_another_invoice(
        tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")

    def write(refund_id, amount, invoice_id="inv1"):
        try:
            object_records.create_collection_record(
                "refunds", {"id": refund_id, "payment_id": "p1", "invoice_id": invoice_id,
                            "amount_cents": str(amount), "refunded_on": "2026-07-25",
                            "owner_id": "ann"},
                base_dir=site.data, actor="some_action")
        except Exception:  # noqa: BLE001
            return "refused"
        return "landed"

    assert write("r1", 12000) == "refused"
    assert write("r2", 100, invoice_id="") == "refused"      # the payment's invoice, or nothing
    assert write("r3", 10000) == "landed"
    assert write("r4", 1) == "refused"
    assert refunded_against(site, "p1") == 10000


# --- an admin's edit or delete, overlapping another writer ----------------------------


def test_an_admin_raising_a_payment_while_another_payment_lands(tmp_path, monkeypatch):
    """p1 is 4000 on a 10000 invoice. An admin raises it to 9000 (the hook
    allows it: 9000 fits once p1's own 4000 is excluded); before the write,
    another payment of 5000 lands (it fits beside 4000).

    Before: both landed, 14000 received -- an edit kept its old number, so
    nothing serialized it."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "p1")

    edit, other = overlap(monkeypatch, "update_collection_record", "payments",
                          lambda: site.put("payments", "p1", "admin", {"amount_cents": "9000"}),
                          lambda: pay(site, "p2", 5000))

    must(other[0] in (200, 201), f"p2 did not land: {other}")
    assert net_received(site) <= 10000, f"{net_received(site)} received against 10000"
    assert edit[0] == 409, edit
    assert site.get("payments", "p1")["amount_cents"] == "4000"


def test_an_admin_deleting_a_payment_while_a_refund_of_it_lands(tmp_path, monkeypatch):
    """The hook refuses to delete a payment that has refunds. An admin's
    delete passes it (none yet); before the delete, a refund lands.

    Before: the payment was deleted from under its refund."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 5000), "p1")

    deleted, refunded = overlap(monkeypatch, "delete_collection_record", "payments",
                                lambda: site.delete("payments", "p1", "admin"),
                                lambda: refund(site, "r1", "p1", 2000))

    must(refunded[0] in (200, 201), f"the refund did not land: {refunded}")
    assert site.exists("payments", "p1"), "a refunded payment was deleted from under its refund"
    assert deleted[0] == 409, deleted


def test_an_admin_lowering_a_payment_while_a_refund_of_it_lands(tmp_path, monkeypatch):
    """p1 is 5000. An admin lowers it to 3000 (nothing refunded yet, so the
    hook allows it); before the write a refund of 4000 lands.

    Before: 4000 refunded against a 3000 payment."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 5000), "p1")

    edit, refunded = overlap(monkeypatch, "update_collection_record", "payments",
                             lambda: site.put("payments", "p1", "admin", {"amount_cents": "3000"}),
                             lambda: refund(site, "r1", "p1", 4000))

    must(refunded[0] in (200, 201), f"the refund did not land: {refunded}")
    paid = int(site.get("payments", "p1")["amount_cents"])
    assert refunded_against(site, "p1") <= paid, f"{refunded_against(site, 'p1')} refunded on {paid}"
    assert edit[0] == 409, edit


# --- checkout's gift-card payment, and a check that cannot read -----------------------


def test_a_gift_card_payment_that_no_longer_fits_is_refused_and_the_card_is_given_back(
        tmp_path, monkeypatch):
    """checkout raises the invoice, debits the card, then records the card's
    payment at the storage level. Here, between the debit and that write,
    the whole bill is paid by another door (a storage-level payment of the
    full total), so the card's payment would take the invoice past it.

    Before: it landed (14000 received on an 11000 invoice) and the card
    stayed debited. Now it is refused where it lands, and checkout's own
    compensation gives the card its money back."""
    import test_promotions as shop

    data_dir, objects_root = shop.setup_env(tmp_path, monkeypatch, settings=shop.TAXED)
    shop.basket_of(objects_root, data_dir)
    shop.wallet(data_dir)
    shop.credit(data_dir, "gc1", 3000)

    def the_whole_bill_paid_elsewhere():
        (invoice,) = object_records.read_collection_records("invoices", base_dir=data_dir)
        object_records.create_collection_record(
            "payments", {"id": "p-elsewhere", "invoice_id": invoice["id"],
                         "amount_cents": invoice["total_cents"], "method": "card",
                         "received_on": shop.TODAY, "status": "received",
                         "owner_id": invoice.get("owner_id", "")},
            base_dir=data_dir, actor="webhook_stripe")
        return invoice

    placed, invoice = overlap(monkeypatch, "create_collection_record", "payments",
                              lambda: shop.checkout(objects_root, customer_email="ada@example.com",
                                                    gift_card_code="GC-TEST"),
                              the_whole_bill_paid_elsewhere)

    received = sum(int(row["amount_cents"]) for row in shop.rows(data_dir, "payments")
                   if row["invoice_id"] == invoice["id"])
    assert received <= int(invoice["total_cents"]), f"{received} on {invoice['total_cents']}"
    assert placed["gift_card_applied_cents"] == 0, placed
    assert "reversed" in placed["gift_card_error"], placed
    assert object_records.get_collection_record(
        "wallets", "gc1", base_dir=data_dir)["balance_minor"] == "3000"


def test_the_locked_check_fails_closed_when_it_cannot_read(tmp_path, monkeypatch):
    """The check's own read of the ledger fails: the write is refused
    (503, retry), never let through as "nothing received yet"."""
    site = payments_site(tmp_path, monkeypatch)
    real = object_records.read_collection_records_where

    def failing(collection, *args, **kwargs):
        if collection == "payments":
            raise OSError("simulated: payments is unreadable")
        return real(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "read_collection_records_where", failing)
    outcome = storage_payment(site, "s1", 100)
    try:
        storage_payment_error = None
        object_records.create_collection_record(
            "payments", {"id": "s2", "invoice_id": "inv1", "amount_cents": "100",
                         "method": "card", "received_on": "2026-07-24", "owner_id": "ann"},
            base_dir=site.data, actor="webhook_stripe")
    except Exception as exc:  # noqa: BLE001
        storage_payment_error = exc
    monkeypatch.setattr(object_records, "read_collection_records_where", real)

    assert outcome == "refused"
    assert site.rows("payments") == [], "a payment landed on a ledger nobody could read"
    assert getattr(storage_payment_error, "status", None) == 503, storage_payment_error
    assert getattr(storage_payment_error, "code", None) == "check_unavailable"
