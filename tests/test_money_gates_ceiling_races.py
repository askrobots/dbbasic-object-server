"""Two payments at once, two refunds at once: the ceilings hold under
overlap.

A pre-write hook runs before the write lock (AGENTS.md: "hooks cannot
close a race"). hook_payments and hook_refunds each check a SUM -- received
against the invoice, refunded against the payment -- so two requests
submitted together each summed a ledger that did not contain the other,
both passed, and together went over. `unique` cannot express a sum.

v3 of the schemas closed that for hooked writers with a per-parent
sequence (payments.invoice_seq, refunds.payment_seq) declared unique. v4
closes it for every writer with a schema `locked_checks` entry:
object_records calls hook_payments.LOCKED_CHECK / hook_refunds.LOCKED_CHECK
inside the write lock, holding the "ledger" check lock that every write to
payments, refunds, invoices, invoice_lines and app_settings takes. The
sequence columns are retired (kept, blank, unconstrained). What v3 did not
cover -- writers below the hook, admin edits, inputs in other collections
-- is in tests/test_money_gates_locked_ceilings.py.

Three kinds of evidence, because each alone would be weak:

  * the deterministic overlap through the real HTTP path (request B runs
    start to finish between A's hook and A's persist) -- the exact window;
  * real threads, all through the hook on one snapshot before any of them
    writes -- the worst case, where without a check in the lock every one
    lands;
  * separate processes hammering one invoice with no choreography at all
    -- the shape of a worker pool -- where the only claim is the invariant.

Each was run with no check in the lock (before v3) and seen to fail: both
payments of the overlap landed, all twelve threads landed, and the six
processes left 14300 received against the 10000 invoice.
"""

import importlib.util
import json
import subprocess
import sys
import threading
import time

import pytest

import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    PACKAGES, REPO_ROOT, fresh_handler_index, must, net_received, ok, overlap_two_creates, pay,
    payments_site, refund,
)


# --- the schema ------------------------------------------------------------------


def test_the_ceilings_are_locked_checks_and_the_sequences_are_retired():
    payments = json.loads((PACKAGES / "app-payments" / "schemas" / "payments.json").read_text())
    refunds = json.loads((PACKAGES / "app-payments" / "schemas" / "refunds.json").read_text())

    (overpayment,) = payments["locked_checks"]
    assert (overpayment["object"], overpayment["function"], overpayment["lock"]) == (
        "hook_payments", "LOCKED_CHECK", "ledger")
    # invoice_credits since payments v7: a credit note cancels debt, so the
    # ceiling subtracts it, under the same lock.
    assert sorted(overpayment["reads"]) == ["app_settings", "invoice_credits", "invoice_lines",
                                            "invoices", "refunds"]
    (refundable,) = refunds["locked_checks"]
    assert (refundable["object"], refundable["function"], refundable["lock"]) == (
        "hook_refunds", "LOCKED_CHECK", "ledger")
    # payments for the headroom; the rest since refunds v6 for the line a
    # refund cites (on the bill's order, never more than was sold).
    assert refundable["reads"] == ["payments", "order_lines", "orders", "invoices",
                                   "invoice_lines", "goodwill"]
    # The v3 sequence columns stay (no data dropped); nothing constrains them.
    for schema, name in ((payments, "invoice_seq"), (refunds, "payment_seq")):
        assert "unique" not in schema
        (field,) = [f for f in schema["fields"] if f["name"] == name]
        assert field["type"] == "integer"
        assert name not in schema["forms"]["default"]["fields"]


# --- payments: the exact window, over HTTP ----------------------------------------


def test_two_overlapping_payments_cannot_together_pass_the_ceiling(tmp_path, monkeypatch):
    """A 10000 invoice. Request A (6000) passes its hook; before A's
    persist, request B (6000) runs start to finish; then A persists.

    With nothing in the lock: both 201, 12000 received against 10000. Now
    B lands and A is refused inside the lock, by the ceiling itself,
    measured against the ledger B is already in."""
    site = payments_site(tmp_path, monkeypatch)

    first, second = overlap_two_creates(monkeypatch, "payments",
                                        lambda: pay(site, "p1", 6000),
                                        lambda: pay(site, "p2", 6000))

    assert second[0] in (200, 201), second
    assert first[0] == 409 and first[1]["code"] == "check_refused", first
    assert first[1]["check"] == "overpayment"
    assert "remaining balance of 4000" in first[1]["error"]
    assert net_received(site) == 6000
    assert [row["id"] for row in site.rows("payments")] == ["p2"]


def test_the_refused_payment_is_refused_the_same_way_when_it_is_tried_again(
        tmp_path, monkeypatch):
    """Tried again, A gets the same sentence from the lock (the hook no
    longer answers early) and what is actually still owed fits."""
    site = payments_site(tmp_path, monkeypatch)
    overlap_two_creates(monkeypatch, "payments",
                        lambda: pay(site, "p1", 6000), lambda: pay(site, "p2", 6000))

    status, body = pay(site, "p1", 6000)
    assert status == 409 and body["code"] == "check_refused", body
    assert "remaining balance of 4000" in body["error"]
    ok(pay(site, "p3", 4000), "what is actually still owed")

    assert net_received(site) == 10000


def test_two_overlapping_payments_that_both_fit_both_land(tmp_path, monkeypatch):
    """v3's cost is gone: the sequence refused the loser of an overlap even
    when both fitted, because nothing had checked it against the ledger it
    would land on. The locked check does exactly that, so both land."""
    site = payments_site(tmp_path, monkeypatch)

    first, second = overlap_two_creates(monkeypatch, "payments",
                                        lambda: pay(site, "p1", 3000),
                                        lambda: pay(site, "p2", 3000))

    assert first[0] in (200, 201) and second[0] in (200, 201), (first, second)
    assert net_received(site) == 6000


def test_overlapping_payments_on_different_invoices_do_not_get_in_each_others_way(
        tmp_path, monkeypatch):
    """Payments on two invoices both land. (They do wait for each other --
    the ledger lock is one lock, not one per invoice -- for the length of
    one check and one append.)"""
    site = payments_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "invoices", {"id": "inv2", "number": "INV-2", "customer_name": "Other",
                     "total_cents": "5000", "owner_id": "ann"},
        base_dir=site.data, actor="billing_runner")

    first, second = overlap_two_creates(monkeypatch, "payments",
                                        lambda: pay(site, "p1", 6000),
                                        lambda: pay(site, "p2", 5000, invoice_id="inv2"))

    assert first[0] in (200, 201) and second[0] in (200, 201), (first, second)


def test_a_client_cannot_put_a_number_in_the_retired_sequence(tmp_path, monkeypatch):
    """A value in the retired column would only look meaningful. On create
    the hook blanks it; after that it is frozen like the rest of the
    payment, for an admin too."""
    site = payments_site(tmp_path, monkeypatch)

    created = ok(site.post("payments", "ann", {
        "id": "p1", "invoice_id": "inv1", "amount_cents": "1000", "received_on": "2026-07-24",
        "invoice_seq": "999"}), "payment with a typed sequence")
    assert created["invoice_seq"] == ""

    for who in ("ann", "admin"):
        status, body = site.put("payments", "p1", who, {"invoice_seq": "7"})
        assert status == 409 and body["code"] == "hook_rejected", (who, body)
    assert site.get("payments", "p1")["invoice_seq"] == ""


def test_under_the_allow_policy_overlapping_payments_both_land(tmp_path, monkeypatch):
    """payments.overpayment_policy=allow means no ceiling: two payments at
    once do not refuse each other, and neither does a trusted writer."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("app_settings", "admin", {"id": "s1", "key": "payments.overpayment_policy",
                                           "value": "allow"}), "policy")

    first, second = overlap_two_creates(
        monkeypatch, "payments",
        lambda: site.post("payments", "ann", {"id": "p1", "invoice_id": "inv1",
                                              "amount_cents": "9000", "received_on": "2026-07-24",
                                              "invoice_seq": "5"}),
        lambda: pay(site, "p2", 9000))
    assert first[0] in (200, 201) and second[0] in (200, 201), (first, second)

    object_records.create_collection_record(
        "payments", {"id": "p-stripe", "invoice_id": "inv1", "amount_cents": "100",
                     "method": "card", "received_on": "2026-07-24", "owner_id": "ann"},
        base_dir=site.data, actor="webhook_stripe")
    assert [row["invoice_seq"] for row in site.rows("payments")] == ["", "", ""]
    assert net_received(site) == 18100


def test_an_admin_moving_a_payment_is_checked_against_the_invoice_it_joins(
        tmp_path, monkeypatch):
    """Moving a payment adds it to another invoice, and that invoice's
    ceiling decides -- in the lock, as for a new payment there."""
    site = payments_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "invoices", {"id": "inv2", "number": "INV-2", "customer_name": "Other",
                     "total_cents": "9000", "owner_id": "ann"},
        base_dir=site.data, actor="billing_runner")
    ok(pay(site, "p1", 1000), "first on inv1")
    ok(pay(site, "p2", 2000), "second on inv1")
    ok(pay(site, "q1", 3000, invoice_id="inv2"), "first on inv2")
    ok(pay(site, "q2", 3000, invoice_id="inv2"), "second on inv2")

    ok(site.put("payments", "p2", "admin", {"invoice_id": "inv2"}), "admin moves p2 to inv2")
    assert net_received(site, "inv2") == 8000

    with pytest.raises(object_records.CheckRefusedError) as refused:
        object_records.update_collection_record(
            "payments", "p2", {"amount_cents": "4000"}, base_dir=site.data, actor="admin")
    assert "remaining balance of 3000" in str(refused.value)   # 9000 less the other two
    ok(pay(site, "p3", 500), "inv1 carries on")
    assert net_received(site, "inv2") == 8000 and net_received(site, "inv1") == 1500


# --- refunds: the exact window, over HTTP ------------------------------------------


def test_two_overlapping_refunds_cannot_together_exceed_the_payment(tmp_path, monkeypatch):
    """A 10000 payment. Two refunds of 6000 overlap.

    With nothing in the lock: both 201, 12000 refunded against 10000."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")

    first, second = overlap_two_creates(monkeypatch, "refunds",
                                        lambda: refund(site, "r1", "p1", 6000),
                                        lambda: refund(site, "r2", "p1", 6000))

    assert second[0] in (200, 201), second
    assert first[0] == 409 and first[1]["code"] == "check_refused", first
    assert first[1]["check"] == "refundable"
    assert "exceeds the refundable 4000" in first[1]["error"]
    refunded = sum(int(row["amount_cents"]) for row in site.rows("refunds", payment_id="p1"))
    assert refunded == 6000

    status, body = refund(site, "r1", "p1", 6000)
    assert status == 409 and "exceeds the refundable 4000" in body["error"], body
    ok(refund(site, "r3", "p1", 4000), "what is actually left")


def test_the_actions_refund_is_checked_where_it_lands(tmp_path, monkeypatch):
    """action_resolve_dispute and action_disposition_return call the hook
    with action "create" and write its record at the storage level. The
    locked check meets that write too: here the action asked the hook
    first, an HTTP refund landed, and the action's write is refused."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    hook = load_hook("refunds")
    candidate = {"id": "r-action", "payment_id": "p1", "amount_cents": "6000",
                 "refunded_on": "2026-07-25", "owner_id": "ann"}

    verdict = hook.BEFORE_WRITE({"action": "create", "collection": "refunds", "record": candidate})
    must(verdict["record"]["invoice_id"] == "inv1", f"the hook did not stamp: {verdict}")
    ok(refund(site, "r-http", "p1", 6000), "an HTTP refund lands in between")

    with pytest.raises(object_records.CheckRefusedError):
        object_records.create_collection_record("refunds", verdict["record"],
                                                base_dir=site.data, actor="action_resolve_dispute")
    assert [row["id"] for row in site.rows("refunds")] == ["r-http"]


def test_an_admin_repointing_a_refund_is_checked_against_the_payment_it_joins(
        tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 5000), "payment one")
    ok(pay(site, "p2", 5000), "payment two")
    ok(refund(site, "a1", "p1", 100), "refund of p1")
    ok(refund(site, "b1", "p2", 4800), "refund of p2")

    ok(site.put("refunds", "a1", "admin", {"payment_id": "p2"}), "admin re-points a1 at p2")
    assert site.get("refunds", "a1")["invoice_id"] == "inv1"

    with pytest.raises(object_records.CheckRefusedError) as refused:
        object_records.update_collection_record(
            "refunds", "a1", {"amount_cents": "300"}, base_dir=site.data, actor="admin")
    assert "exceeds the refundable 200" in str(refused.value)
    status, body = site.put("refunds", "a1", "admin", {"payment_seq": "9"})
    assert status == 409 and body["code"] == "hook_rejected", body


# --- real threads: every hook on one snapshot, then every write --------------------


def load_hook(name):
    path = PACKAGES / "app-payments" / "objects" / "hook" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"race_hook_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def race(writers, attempt):
    """Run `attempt(n, hooks_done)` on `writers` threads. Each calls
    hooks_done.wait() between its hook and its write, so every hook has
    answered -- on a ledger with none of the others in it -- before any
    write happens. That is the worst case for a look-before-write check."""
    hooks_done = threading.Barrier(writers)
    outcomes = []

    def run(n):
        try:
            outcomes.append(attempt(n, hooks_done))
        except threading.BrokenBarrierError:
            outcomes.append("barrier broke")

    threads = [threading.Thread(target=run, args=(n,)) for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return outcomes


def test_twelve_payments_checked_on_one_snapshot_land_only_what_fits(tmp_path, monkeypatch):
    """Twelve writers each pay 3000 on a 10000 invoice. All twelve hooks run
    before any write, so each sees nothing received and passes -- which is
    correct for each alone. With nothing in the lock all twelve land: 36000
    on a 10000 invoice. With the locked check, exactly the three that fit
    land and nine are refused where they would have landed."""
    site = payments_site(tmp_path, monkeypatch)
    hook = load_hook("payments")

    def attempt(n, hooks_done):
        record = {"id": f"p{n}", "invoice_id": "inv1", "amount_cents": "3000",
                  "received_on": "2026-07-24", "status": "received", "owner_id": "ann"}
        verdict = hook.BEFORE_WRITE({"action": "create", "collection": "payments",
                                     "record": record, "existing": None, "changes": record,
                                     "subject": {"user_id": "ann", "roles": []}}) or {}
        hooks_done.wait(timeout=30)
        if verdict.get("error"):
            return "refused by the hook"
        try:
            object_records.create_collection_record("payments", verdict.get("record", record),
                                                    base_dir=site.data, actor="ann")
        except object_records.CheckRefusedError:
            return "refused in the lock"
        return "landed"

    outcomes = race(12, attempt)

    assert sorted(outcomes) == ["landed"] * 3 + ["refused in the lock"] * 9
    assert net_received(site) == 9000


def test_twelve_refunds_checked_on_one_snapshot_land_only_what_fits(tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    hook = load_hook("refunds")

    def attempt(n, hooks_done):
        record = {"id": f"r{n}", "payment_id": "p1", "amount_cents": "3000",
                  "refunded_on": "2026-07-25", "owner_id": "ann"}
        verdict = hook.BEFORE_WRITE({"action": "create", "collection": "refunds",
                                     "record": record, "existing": None, "changes": record,
                                     "subject": {"user_id": "ann", "roles": []}}) or {}
        hooks_done.wait(timeout=30)
        if verdict.get("error"):
            return "refused by the hook"
        try:
            object_records.create_collection_record("refunds", verdict.get("record", record),
                                                    base_dir=site.data, actor="ann")
        except object_records.CheckRefusedError:
            return "refused in the lock"
        return "landed"

    outcomes = race(12, attempt)

    assert sorted(outcomes) == ["landed"] * 3 + ["refused in the lock"] * 9
    assert sum(int(row["amount_cents"]) for row in site.rows("refunds")) == 9000


# --- separate processes, no choreography --------------------------------------------

_PAYER = """\
import importlib.util, os, random, sys, time
from pathlib import Path
repo, data_dir, who, tries, barrier = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), Path(sys.argv[5])
sys.path.insert(0, repo)
os.environ["DBBASIC_DATA_DIR"] = data_dir
os.environ["DBBASIC_OBJECTS_DIR"] = sys.argv[6]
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
    record = {"id": f"{who}-{n}", "invoice_id": "inv1", "amount_cents": str(amount),
              "received_on": "2026-07-24", "status": "received", "owner_id": "ann"}
    verdict = hook.BEFORE_WRITE({"action": "create", "collection": "payments", "record": record,
                                 "existing": None, "changes": record,
                                 "subject": {"user_id": "ann", "roles": []}}) or {}
    if verdict.get("error"):
        continue                        # over the ceiling as of this read
    try:
        object_records.create_collection_record("payments", verdict.get("record", record),
                                                base_dir=data_dir, actor=who)
        landed += amount
    except object_records.CheckRefusedError:
        continue                        # over the ceiling as it is where it would land
print(landed)
"""


def test_processes_hammering_one_invoice_never_take_it_past_its_total(tmp_path, monkeypatch):
    """Separate interpreters, cold caches, nothing shared but the files: six
    processes each try fifteen payments of 700/1300/2100 against one 10000
    invoice. Far more is offered than is owed. Whatever the interleaving,
    the ledger must end at or under 10000 -- and must still be RIGHT about
    what is left: exactly the remaining balance is accepted afterwards, and
    one cent more is not."""
    site = payments_site(tmp_path, monkeypatch)
    script = tmp_path / "_payer.py"
    script.write_text(_PAYER)
    barrier = tmp_path / "go"
    running = [
        subprocess.Popen(
            [sys.executable, str(script), str(REPO_ROOT), str(site.data), f"w{p}", "15", str(barrier),
             str(site.root)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for p in range(6)
    ]
    time.sleep(0.5)                 # let every interpreter reach its wait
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
        ok(pay(site, "the-rest", 10000 - received), "exactly what is left")
    status, body = pay(site, "one-more", 1)
    assert status == 409 and "remaining balance of 0 cents" in body["error"], body
