"""Payments and refunds after they are recorded: what is frozen, for whom,
and that the legitimate paths still work.

tests/test_findings_money_gates.py holds the reproductions (a payment
raised past its invoice by an edit, a refund deleted and issued again...).
Those say what must be refused. This file is the other half of the same
change: the position hook_payments and hook_refunds now take, stated as
behaviour, so that loosening or tightening it is a visible edit here.

The position (conservative, because the owner had not decided otherwise):

  * somebody who is not an admin may change `status` and `notes` on a
    payment and `reason` on a refund, and nothing else; and may delete
    neither;
  * an admin may edit and delete both, through the same invariants a
    create faces;
  * trusted server-side writers (the Stripe webhook, checkout,
    resolve_bank_line) go through object_records and are not gated by
    the hooks -- only by the schema.

Driven like the findings file: the real ASGI app, real packages, permission
enforcement on, a signed-in non-admin (`ann`); `admin` is the admin token.
"""

import sys

import pytest

import object_handlers
import object_records
from test_findings_money_gates import (  # noqa: F401  (fresh_handler_index is autouse)
    build_site, failing_reads, fresh_handler_index, must, ok, pay, payments_site, refund,
)


def hook_refused(result, status=409):
    got, body = result
    assert got == status and body.get("code") == "hook_rejected", (got, body)
    return body["error"]


def check_refused(result, status=409):
    """The ceiling and the ledger invariants are a `locked_checks` entry now,
    decided inside the write lock: 409 check_refused with the sentence the
    hook used to give a moment earlier as 409 hook_rejected."""
    got, body = result
    assert got == status and body.get("code") == "check_refused", (got, body)
    return body["error"]


def forbidden(result):
    """Deleting recorded money is a permission rule now (no delete grant and
    the owner fallback denied), not a hook refusal."""
    got, body = result
    assert got == 403 and body.get("code") == "forbidden", (got, body)


def refused_as_unreadable(result):
    """The hook answers 503 for a read it could not make, and the server
    relays it (object_server._apply_before_write_hook), so the client sees
    something to retry rather than a bad request."""
    got, body = result
    assert got == 503 and body.get("code") == "hook_rejected", (got, body)
    assert "could not be read" in body["error"], body


# --- payments: the person who recorded it --------------------------------------


def test_the_owner_can_still_bounce_a_payment_and_annotate_it(tmp_path, monkeypatch):
    """The two things a payment's owner legitimately does to it afterwards:
    a cheque bounces (the schema's one transition), and a note is added."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "payment")

    ok(site.put("payments", "p1", "ann", {"notes": "cheque 1042, second presentation"}), "note")
    ok(site.put("payments", "p1", "ann", {"status": "bounced"}), "bounce")

    stored = site.get("payments", "p1")
    assert (stored["status"], stored["notes"]) == ("bounced", "cheque 1042, second presentation")
    assert stored["amount_cents"] == "4000"
    assert site.get("invoices", "inv1")["payments_received_cents"] == "0"


@pytest.mark.parametrize("change", [
    {"amount_cents": "3999"},          # lowering is an edit too: that is a refund
    {"amount_cents": "-5"},
    {"invoice_id": "inv2"},
    {"received_on": "2026-01-01"},
    {"method": "cash"},
    {"reference": "something else"},
], ids=lambda change: next(iter(change)) + "=" + next(iter(change.values())))
def test_the_owner_cannot_edit_what_a_payment_records(tmp_path, monkeypatch, change):
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Other"}),
       "second invoice")
    ok(pay(site, "p1", 4000), "payment")
    before = site.get("payments", "p1")

    error = hook_refused(site.put("payments", "p1", "ann", change))

    assert "not edited" in error and next(iter(change)) in error
    assert site.get("payments", "p1") == before


def test_a_form_that_posts_every_field_back_unchanged_is_not_an_edit(tmp_path, monkeypatch):
    """The generated form submits everything it shows. Sending the amount
    back as it is must not read as an attempt to change it -- only the
    note changed."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "payment")
    stored = site.get("payments", "p1")

    ok(site.put("payments", "p1", "ann", {
        "invoice_id": stored["invoice_id"], "amount_cents": stored["amount_cents"],
        "method": stored["method"], "received_on": stored["received_on"],
        "reference": stored["reference"], "notes": "paid at the counter"}), "form post")

    assert site.get("payments", "p1")["notes"] == "paid at the counter"


def test_the_owner_cannot_delete_a_payment_even_one_with_no_refunds(tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "payment")

    forbidden(site.delete("payments", "p1", "ann"))

    assert site.exists("payments", "p1")
    assert site.get("invoices", "inv1")["payments_received_cents"] == "4000"


def test_the_freeze_holds_when_overpayment_is_allowed(tmp_path, monkeypatch):
    """payments.overpayment_policy=allow lifts the CEILING (shops that keep
    customer credit). It says nothing about editing recorded money."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("app_settings", "admin", {"id": "s1", "key": "payments.overpayment_policy",
                                           "value": "allow"}), "policy")
    ok(pay(site, "p1", 15000), "overpayment under the allow policy")

    hook_refused(site.put("payments", "p1", "ann", {"amount_cents": "20000"}))
    forbidden(site.delete("payments", "p1", "ann"))
    assert site.get("payments", "p1")["amount_cents"] == "15000"


# --- payments: an admin ----------------------------------------------------------


def test_an_admin_can_correct_a_payment_amount_within_the_same_ceiling(tmp_path, monkeypatch):
    """Somebody has to be able to repair a mistyped ledger. An admin's edit
    is allowed -- and faces the same arithmetic as a create, counting every
    OTHER payment on the invoice."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "first payment")
    ok(pay(site, "p2", 1000), "second payment")

    ok(site.put("payments", "p1", "admin", {"amount_cents": "9000"}), "raise to the ceiling")
    assert site.get("invoices", "inv1")["balance_due_cents"] == "0"

    error = check_refused(site.put("payments", "p1", "admin", {"amount_cents": "9001"}))
    assert "remaining balance of 9000" in error
    got, body = site.put("payments", "p1", "admin", {"amount_cents": "0"})
    assert got == 400 and "below min" in body["error"], (got, body)
    assert site.get("payments", "p1")["amount_cents"] == "9000"


def test_an_admin_with_a_session_rather_than_the_token_is_an_admin_too(tmp_path, monkeypatch):
    site = build_site(tmp_path, monkeypatch,
                      ["app-views", "app-settings", "app-invoices", "app-payments"],
                      users=("ann", "root"), roles={"ann": ["manager"], "root": ["admin"]},
                      handlers=True)
    ok(site.post("invoices", "ann", {"id": "inv1", "number": "INV-1", "customer_name": "Acme"}),
       "invoice")
    ok(site.post("invoice_lines", "ann", {"id": "l1", "invoice_id": "inv1", "description": "work",
                                          "quantity": "1", "unit_price_cents": "10000"}), "line")
    ok(pay(site, "p1", 4000), "payment")

    ok(site.put("payments", "p1", "root", {"amount_cents": "4500"}), "admin session edit")
    ok(site.delete("payments", "p1", "root"), "admin session delete")
    assert not site.exists("payments", "p1")


def test_an_admin_cannot_lower_a_payment_below_its_refunds_or_move_it_from_under_them(
        tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Other",
                                     "total_cents": "10000"}), "second invoice")
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    error = check_refused(site.put("payments", "p1", "admin", {"amount_cents": "3999"}))
    assert "4000 cents refunded" in error
    ok(site.put("payments", "p1", "admin", {"amount_cents": "4000"}), "down to what was refunded")

    error = check_refused(site.put("payments", "p1", "admin", {"invoice_id": "inv2"}))
    assert "has refunds" in error
    assert site.get("payments", "p1")["invoice_id"] == "inv1"


def test_an_admin_deletes_a_refunded_payment_only_after_its_refunds(tmp_path, monkeypatch):
    """Two deliberate acts, each attributed in the change log, rather than
    one that leaves a refund pointing at nothing."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    error = check_refused(site.delete("payments", "p1", "admin"))
    assert "delete the refunds first" in error and site.exists("payments", "p1")

    ok(site.delete("refunds", "r1", "admin"), "admin deletes the refund")
    ok(site.delete("payments", "p1", "admin"), "then the payment")
    invoice = site.get("invoices", "inv1")
    assert (invoice["payments_received_cents"], invoice["refunded_cents"]) == ("0", "0")


# --- payments: trusted writers ---------------------------------------------------


def test_storage_level_writers_still_record_and_bounce_payments(tmp_path, monkeypatch):
    """The Stripe webhook and checkout create payments, and
    resolve_bank_line bounces one, through object_records: no hook, by
    design. The freeze must not have reached them."""
    site = payments_site(tmp_path, monkeypatch)
    created = object_records.create_collection_record(
        "payments", {"id": "p-stripe", "invoice_id": "inv1", "amount_cents": "10000",
                     "method": "card", "received_on": "2026-07-24", "status": "received",
                     "reference": "evt_1 cs_1", "owner_id": "ann"},
        base_dir=site.data, actor="webhook_stripe")
    assert created["amount_cents"] == "10000"

    bounced = object_records.update_collection_record(
        "payments", "p-stripe", {"status": "bounced"}, base_dir=site.data,
        actor="action_resolve_bank_line")
    assert bounced["status"] == "bounced"


@pytest.mark.parametrize("collection,record", [
    ("payments", {"id": "p0", "invoice_id": "inv1", "amount_cents": "0",
                  "received_on": "2026-07-24", "owner_id": "ann"}),
    ("payments", {"id": "p0", "invoice_id": "inv1", "amount_cents": "-500",
                  "received_on": "2026-07-24", "owner_id": "ann"}),
    ("refunds", {"id": "r0", "payment_id": "p1", "amount_cents": "-500",
                 "refunded_on": "2026-07-24", "owner_id": "ann"}),
], ids=["zero payment", "negative payment", "negative refund"])
def test_no_writer_can_store_a_non_positive_amount(tmp_path, monkeypatch, collection, record):
    """The hook refuses these over HTTP. The schema's validation.min says
    the same thing to the writers that never reach a hook."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 1000), "payment")

    with pytest.raises(object_records.InvalidRecordPayloadError, match="below min"):
        object_records.create_collection_record(collection, record, base_dir=site.data,
                                                actor="some_handler")
    assert not site.exists(collection, record["id"])


# --- the ceiling -----------------------------------------------------------------


def test_an_invoice_taxed_on_the_document_can_be_paid_in_full(tmp_path, monkeypatch):
    """Checkout computes tax once over the whole sale and stamps it on the
    DOCUMENT; no line states a rate. The lines alone come to 2000 and the
    customer was quoted 2116. A ceiling of "what the lines sum to" would
    refuse the last 116 of a price already agreed."""
    site = payments_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "invoices", {"id": "inv2", "number": "INV-2", "customer_name": "Shopper",
                     "subtotal_cents": "2000", "tax_cents": "116", "total_cents": "2116",
                     "owner_id": "ann"}, base_dir=site.data, actor="action_checkout")
    for line_id, price in (("g1", "1400"), ("post", "600")):
        object_records.create_collection_record(
            "invoice_lines", {"id": line_id, "invoice_id": "inv2", "description": line_id,
                              "quantity": "1", "unit_price_cents": price, "owner_id": "ann"},
            base_dir=site.data, actor="action_checkout")

    check_refused(pay(site, "p0", 2117, invoice_id="inv2"))
    ok(pay(site, "p1", 2116, invoice_id="inv2"), "the quoted total")


def test_the_ceiling_takes_no_side_between_line_tax_and_document_tax(tmp_path, monkeypatch):
    """Postage states a rate (15% of 600 = 90) while the document carries
    the tax the customer was quoted (300). Which is authoritative is an
    open decision; until it is made the gate allows the larger, bounded by
    the stamped total, so it cannot refuse the agreed 2300."""
    site = payments_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "invoices", {"id": "inv2", "number": "INV-2", "customer_name": "Shopper",
                     "subtotal_cents": "2000", "tax_cents": "300", "total_cents": "2300",
                     "owner_id": "ann"}, base_dir=site.data, actor="action_checkout")
    for line_id, price, rate in (("g1", "1400", ""), ("post", "600", "1500")):
        object_records.create_collection_record(
            "invoice_lines", {"id": line_id, "invoice_id": "inv2", "description": line_id,
                              "quantity": "1", "unit_price_cents": price, "tax_rate_bps": rate,
                              "owner_id": "ann"},
            base_dir=site.data, actor="action_checkout")

    check_refused(pay(site, "p0", 2301, invoice_id="inv2"))
    ok(pay(site, "p1", 2300, invoice_id="inv2"), "the quoted total")


def test_an_invoice_with_no_lines_is_capped_by_its_stamped_total(tmp_path, monkeypatch):
    """With no lines there is nothing to sum: the total is the only
    statement of what is owed (a billing-run or imported invoice)."""
    site = payments_site(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "invoices", {"id": "inv2", "number": "INV-2", "customer_name": "Subscriber",
                     "total_cents": "5000", "owner_id": "ann"},
        base_dir=site.data, actor="billing_runner")

    check_refused(pay(site, "p0", 5001, invoice_id="inv2"))
    ok(pay(site, "p1", 5000, invoice_id="inv2"), "the stamped total")


def test_a_stamped_total_lower_than_the_lines_still_bounds_the_payment(tmp_path, monkeypatch):
    """The other direction of stale. The lines say 10000 and the stamp says
    6000 (a line was raised while the handler was not running). The gate
    takes the SMALLER: it never authorises more than either the document or
    its lines say is owed."""
    site = payments_site(tmp_path, monkeypatch)
    monkeypatch.delenv(object_handlers.HANDLERS_ENABLED_ENV)
    ok(site.put("invoices", "inv1", "ann", {"total_cents": "6000"}), "stale-low total")

    error = check_refused(pay(site, "p0", 6001))
    assert "remaining balance of 6000" in error
    ok(pay(site, "p1", 6000), "up to the stamped total")


@pytest.mark.parametrize("collection", ["invoice_lines", "payments", "refunds"])
def test_the_overpayment_gate_refuses_when_one_of_its_reads_fails(tmp_path, monkeypatch, collection):
    """Each read the ceiling depends on: unreadable is a 503 and nothing is
    recorded, never 'no lines', 'nothing received' or 'nothing refunded'.
    The ceiling is decided in LOCKED_CHECK (inside the write lock), so that
    is where the simulated failure must land; the answer is the platform's
    503 check_unavailable."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 4000), "payment")

    real = object_records.read_collection_records_where
    fired = []

    def read(name, *args, **kwargs):
        frame = sys._getframe(1)
        if name == collection and frame.f_code.co_filename.endswith("hook/payments.py"):
            fired.append(frame.f_code.co_name)
            raise OSError(f"simulated: {collection} is unreadable")
        return real(name, *args, **kwargs)

    object_records.read_collection_records_where = read
    try:
        got, body = pay(site, "p2", 1000)
    finally:
        object_records.read_collection_records_where = real
    must(fired, f"the simulated failure of {collection} never fired in the check")

    assert got == 503 and body.get("code") == "check_unavailable", (got, body)
    assert not site.exists("payments", "p2")


# --- refunds ---------------------------------------------------------------------


def test_the_owner_can_reword_a_refund_reason_and_nothing_else(tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Other"}),
       "second invoice")
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    ok(site.put("refunds", "r1", "ann", {"reason": "damaged in transit"}), "reason")
    assert site.get("refunds", "r1")["reason"] == "damaged in transit"

    before = site.get("refunds", "r1")
    for change in ({"amount_cents": "3999"}, {"amount_cents": "6000"}, {"payment_id": "p9"},
                   {"invoice_id": "inv2"}, {"refunded_on": "2026-01-01"}):
        error = hook_refused(site.put("refunds", "r1", "ann", change))
        assert "not edited" in error and next(iter(change)) in error
    assert site.get("refunds", "r1") == before


def test_the_owner_cannot_delete_a_refund(tmp_path, monkeypatch):
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    forbidden(site.delete("refunds", "r1", "ann"))

    assert site.exists("refunds", "r1")
    assert site.get("invoices", "inv1")["refunded_cents"] == "4000"


def test_an_admin_can_correct_a_refund_within_the_payment(tmp_path, monkeypatch):
    """The same gate as a create, counting every OTHER refund of the
    payment."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "first refund")
    ok(refund(site, "r2", "p1", 1000), "second refund")

    ok(site.put("refunds", "r1", "admin", {"amount_cents": "9000"}), "raise to the headroom")
    error = hook_refused(site.put("refunds", "r1", "admin", {"amount_cents": "9001"}))
    assert "exceeds the refundable 9000" in error
    got, body = site.put("refunds", "r1", "admin", {"amount_cents": "-1"})
    assert got == 400 and "below min" in body["error"], (got, body)
    ok(site.put("refunds", "r1", "admin", {"amount_cents": "2000"}), "lower")

    assert site.get("refunds", "r1")["amount_cents"] == "2000"
    assert site.get("payments", "p1")["refunded_cents"] == "3000"


def test_an_admin_repointing_a_refund_carries_the_new_payments_invoice(tmp_path, monkeypatch):
    """invoice_id always comes from the payment. Moving a refund to another
    payment re-stamps it; setting invoice_id to something the payment does
    not say is refused rather than silently corrected."""
    site = payments_site(tmp_path, monkeypatch)
    ok(site.post("invoices", "ann", {"id": "inv2", "number": "INV-2", "customer_name": "Other",
                                     "total_cents": "8000"}), "second invoice")
    ok(pay(site, "p1", 10000), "payment on inv1")
    ok(pay(site, "p2", 8000, invoice_id="inv2"), "payment on inv2")
    ok(refund(site, "r1", "p1", 4000), "refund of p1")

    error = hook_refused(site.put("refunds", "r1", "admin", {"invoice_id": "inv2"}))
    assert "its payment's invoice" in error

    ok(site.put("refunds", "r1", "admin", {"payment_id": "p2"}), "re-point")
    stored = site.get("refunds", "r1")
    assert (stored["payment_id"], stored["invoice_id"]) == ("p2", "inv2")
    assert site.get("invoices", "inv1")["refunded_cents"] == "0"
    assert site.get("invoices", "inv2")["refunded_cents"] == "4000"

    error = hook_refused(site.put("refunds", "r1", "admin", {"payment_id": "p1",
                                                             "amount_cents": "10001"}))
    assert "exceeds the refundable 10000" in error


def test_an_admin_deleting_a_refund_reopens_its_headroom_deliberately(tmp_path, monkeypatch):
    """The thing the owner can no longer do by accident, an admin can do on
    purpose -- and the change log says who."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 10000), "full refund")

    ok(site.delete("refunds", "r1", "admin"), "admin delete")
    ok(refund(site, "r2", "p1", 10000), "refund again")
    assert [row["id"] for row in site.rows("refunds")] == ["r2"]


def test_the_refund_gate_refuses_when_its_read_fails(tmp_path, monkeypatch):
    """Unreadable refund history is a 503, never 'nothing refunded yet'."""
    site = payments_site(tmp_path, monkeypatch)
    ok(pay(site, "p1", 10000), "payment")
    ok(refund(site, "r1", "p1", 4000), "refund")

    with failing_reads("refunds", "hook/refunds.py") as fired:
        result = refund(site, "r2", "p1", 1000)
    must(fired, "the simulated failure never fired in the hook")

    refused_as_unreadable(result)
    assert not site.exists("refunds", "r2")
