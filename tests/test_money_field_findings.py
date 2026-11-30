"""Findings from simulations run with permission enforcement on: ordinary
signed-in users could write money and access fields on rows they own or on
shared rows.

Every test here calls the app the way such a user would -- the real ASGI app
in this process, enforcement ON, scripts/try_package.py's Sandbox -- because
the in-process tests call the reactions that legitimately write these fields
and so could never see who else could. The fixes are declarations (field
permissions, rules, retractions); the tests assert both halves: the person
who must not is refused, and the staff role or reaction who must still can.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_ids
import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]


def _fragment(package):
    return json.loads((ROOT / "packages" / package / "permissions/rules.json").read_text())


def _retracted(package):
    return [{k: v for k, v in rule.items() if k != "reason"}
            for rule in _fragment(package).get("retracted", [])]


# -- 1. app-invoices: the payer owns the invoice ------------------------------

@pytest.fixture()
def billing_desk():
    with Sandbox(["app-invoices"]) as box:
        box.add_user("cust")
        box.add_user("maria", roles=["manager"])
        status, body = box.call("admin", "POST", "/collections/invoices/records",
                                {"number": "INV-1", "customer_name": "Cust",
                                 "status": "sent", "owner_id": "cust"})
        assert status == 201
        invoice = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/invoice_lines/records",
                                {"invoice_id": invoice, "description": "work",
                                 "quantity": "1", "unit_price_cents": "5000",
                                 "owner_id": "cust"})
        assert status == 201
        box.invoice, box.line = invoice, body["record"]["id"]
        yield box


def test_the_customer_who_owns_an_invoice_cannot_mark_it_paid(billing_desk):
    """Checkout and the subscription biller make the CUSTOMER the invoice's
    owner. PUT status=paid answered 200: dunning stopped with the balance
    unchanged, and app-shop's fulfillment ships on status=paid."""
    box = billing_desk
    for change in ({"status": "paid"}, {"status": "void"}, {"total_cents": "0"},
                   {"due_date": "2099-01-01"}, {"doc_type": "quote"},
                   {"dunning_level": "9"}, {"paid_at": "2026-01-01T00:00:00Z"}):
        status, body = box.call("cust", "PUT",
                                f"/collections/invoices/records/{box.invoice}", change)
        assert status == 403, (change, body)
    status, body = box.call("admin", "GET", f"/collections/invoices/records/{box.invoice}")
    assert body["record"]["status"] == "sent"


def test_the_customer_cannot_reprice_or_delete_what_they_were_billed(billing_desk):
    """A line's price restates the bill once the totals handler runs; deleting
    the invoice or a line erases it."""
    box = billing_desk
    status, _ = box.call("cust", "PUT", f"/collections/invoice_lines/records/{box.line}",
                         {"unit_price_cents": "0"})
    assert status == 403
    status, _ = box.call("cust", "POST", "/collections/invoice_lines/records",
                         {"invoice_id": box.invoice, "description": "credit",
                          "quantity": "1", "unit_price_cents": "-5000"})
    assert status == 403
    status, _ = box.call("cust", "DELETE", f"/collections/invoice_lines/records/{box.line}")
    assert status == 403
    status, _ = box.call("cust", "DELETE", f"/collections/invoices/records/{box.invoice}")
    assert status == 403
    status, body = box.call("cust", "GET", f"/collections/invoices/records/{box.invoice}")
    assert status == 200 and body["record"]["status"] == "sent"


def test_billing_staff_still_move_a_customers_invoice(billing_desk):
    """The staff role is the one that sends, settles and voids, on invoices
    owned by the customer (which the old owner_id transition guards refused)."""
    box = billing_desk
    status, body = box.call("maria", "PUT",
                            f"/collections/invoices/records/{box.invoice}",
                            {"status": "paid"})
    assert status == 200 and body["record"]["status"] == "paid", body
    # Repricing a line of an issued bill in place is no longer anyone's
    # (object_corrections, the Corner Cup finding): the line is voided with
    # a reason and the right one added, or a paid bill is corrected by a
    # new record citing the line.
    status, body = box.call("maria", "PUT",
                            f"/collections/invoice_lines/records/{box.line}",
                            {"unit_price_cents": "4500"})
    assert status == 409 and body["check"] == "settled_line", body


def test_the_withdrawn_invoice_grants_are_retracted():
    retracted = _retracted("app-invoices")
    for collection in ("invoices", "invoice_lines"):
        assert {"effect": "allow", "principal": "registered",
                "actions": ["create", "read", "update", "delete"],
                "collection": collection,
                "row_filter": {"owner_id": "$user_id"}} in retracted


# -- 2. app-payments: refunds are staff work ----------------------------------

@pytest.fixture()
def paid_customer():
    with Sandbox(["app-payments"]) as box:
        box.add_user("cust")
        box.add_user("maria", roles=["manager"])
        status, body = box.call("admin", "POST", "/collections/invoices/records",
                                {"number": "INV-1", "customer_name": "Cust",
                                 "status": "sent", "total_cents": "5000",
                                 "owner_id": "cust"})
        assert status == 201
        box.invoice = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/payments/records",
                                {"invoice_id": box.invoice, "amount_cents": "5000",
                                 "received_on": "2026-11-01", "owner_id": "cust"})
        assert status == 201, body
        box.payment = body["record"]["id"]
        yield box


def test_a_customer_cannot_refund_their_own_payment(paid_customer):
    """POST /collections/refunds as the payment's owner answered 201 and the
    books journalled it: money out, decided by the person receiving it.
    Customer-initiated refunds go through returns and disputes, which a
    member of staff decides."""
    box = paid_customer
    status, body = box.call("cust", "POST", "/collections/refunds/records",
                            {"payment_id": box.payment, "amount_cents": "5000",
                             "refunded_on": "2026-11-02"})
    assert status == 403, body
    status, body = box.call("admin", "GET",
                            f"/collections/refunds/records?payment_id={box.payment}")
    assert body["records"] == []


def test_staff_refund_and_the_customer_reads_it(paid_customer):
    box = paid_customer
    status, body = box.call("maria", "POST", "/collections/refunds/records",
                            {"payment_id": box.payment, "amount_cents": "2000",
                             "refunded_on": "2026-11-02", "owner_id": "maria"})
    assert status == 201, body
    refund = body["record"]["id"]
    # the customer's refund rows are theirs to read, never to edit
    status, body = box.call("admin", "PUT", f"/collections/refunds/records/{refund}",
                            {"owner_id": "cust"})
    assert status == 200, body
    status, body = box.call("cust", "GET", f"/collections/refunds/records/{refund}")
    assert status == 200 and body["record"]["amount_cents"] == "2000"
    status, body = box.call("cust", "PUT", f"/collections/refunds/records/{refund}",
                            {"reason": "changed my mind"})
    assert status == 403, body


def test_the_withdrawn_refund_grant_is_retracted():
    retracted = _retracted("app-payments")
    assert {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update"], "collection": "refunds",
            "row_filter": {"owner_id": "$user_id"}} in retracted


# -- 3. app-billing: the subscriber may cancel, not reprice -------------------

@pytest.fixture()
def subscriber():
    with Sandbox(["app-billing"]) as box:
        box.add_user("sub")
        box.add_user("maria", roles=["manager"])
        plans = {}
        for code, base in (("pro", "5000"), ("free", "0")):
            status, body = box.call("admin", "POST", "/collections/billing_plans/records",
                                    {"name": code, "code": code, "period": "month",
                                     "base_minor": base})
            assert status == 201, body
            plans[code] = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/subscriptions/records",
                                {"plan_id": plans["pro"], "status": "past_due",
                                 "customer_name": "Sub", "current_period_start": "2026-11-01",
                                 "current_period_end": "2026-12-01", "owner_id": "sub"})
        assert status == 201, body
        box.plans, box.subscription = plans, body["record"]["id"]
        yield box


def test_a_subscriber_cannot_restore_service_reprice_or_extend_their_own_subscription(subscriber):
    """Every one of these answered 200: past_due -> active without paying, a
    price cut to the free plan, and years of service before the biller next
    closes a period."""
    box = subscriber
    path = f"/collections/subscriptions/records/{box.subscription}"
    for change in ({"status": "active"}, {"plan_id": box.plans["free"]},
                   {"current_period_end": "2036-01-01"}, {"trial_ends_on": "2036-01-01"},
                   {"billing_mode": "wallet"}, {"current_period_start": "2030-01-01"}):
        status, body = box.call("sub", "PUT", path, change)
        assert status == 403, (change, body)
    status, _ = box.call("sub", "DELETE", path)
    assert status == 403
    status, body = box.call("sub", "POST", "/collections/subscriptions/records",
                            {"plan_id": box.plans["pro"], "customer_name": "Sub"})
    assert status == 403, body
    record = box.call("admin", "GET", path)[1]["record"]
    assert (record["status"], record["plan_id"], record["current_period_end"]) == (
        "past_due", box.plans["pro"], "2026-12-01")


def test_a_subscriber_may_still_cancel_and_staff_restore_service(subscriber):
    box = subscriber
    path = f"/collections/subscriptions/records/{box.subscription}"
    status, body = box.call("sub", "PUT", path, {"cancel_at_period_end": "true",
                                                 "notes": "moving abroad"})
    assert status == 200 and body["record"]["cancel_at_period_end"] == "true", body
    status, body = box.call("sub", "GET", path)
    assert status == 200
    status, body = box.call("maria", "PUT", path, {"status": "active"})
    assert status == 200 and body["record"]["status"] == "active", body


def test_the_withdrawn_subscription_grant_is_retracted():
    assert {"effect": "allow", "principal": "registered",
            "actions": ["create", "read", "update", "delete"], "collection": "subscriptions",
            "row_filter": {"owner_id": "$user_id"}} in _retracted("app-billing")


# -- 4. app-promotions: codes are the shop's ----------------------------------

@pytest.fixture()
def promo_shop():
    with Sandbox(["app-promotions"]) as box:
        box.add_user("cust")
        box.add_user("other")
        box.add_user("maria", roles=["manager"])
        status, body = box.call("admin", "POST", "/collections/promotions/records",
                                {"code": "TEN", "kind": "percent", "value": "10",
                                 "owner_id": "shop"})
        assert status == 201, body
        box.promotion = body["record"]["id"]
        status, body = box.call("admin", "POST", "/collections/orders/records",
                                {"number": "SO-1", "customer_name": "Other",
                                 "owner_id": "other"})
        assert status == 201, body
        # Written the way action_checkout writes it: in process, under the
        # basket's owner.
        for owner, email in (("other", "other@example.com"), ("cust", "cust@example.com")):
            object_records.create_collection_record(
                "promotion_redemptions",
                {"id": object_ids.new_uuid4(), "promotion_id": box.promotion,
                 "code_used": "TEN", "kind": "percent", "value": "10",
                 "order_id": body["record"]["id"], "customer_email": email,
                 "discount_cents": "100", "owner_id": owner},
                base_dir=box.data_dir)
        yield box


def test_a_customer_cannot_create_or_raise_a_discount_code(promo_shop):
    """Any signed-in customer POSTed a 100%-off code (201) or raised a live
    code's value (200)."""
    box = promo_shop
    status, body = box.call("cust", "POST", "/collections/promotions/records",
                            {"code": "FREE", "kind": "percent", "value": "100"})
    assert status == 403, body
    status, body = box.call("cust", "PUT", f"/collections/promotions/records/{box.promotion}",
                            {"value": "100"})
    assert status in (403, 404), body
    assert box.call("admin", "GET",
                    f"/collections/promotions/records/{box.promotion}")[1]["record"]["value"] == "10"


def test_a_customer_lists_no_codes_and_only_their_own_redemptions(promo_shop):
    """Every redemption (other customers' emails and orders) and every code,
    unpublished ones included, were readable by any signed-in user."""
    box = promo_shop
    status, body = box.call("cust", "GET", "/collections/promotions/records")
    assert status == 403 or body.get("records") == [], body
    status, body = box.call("cust", "GET", "/collections/promotion_redemptions/records")
    assert status == 200, body
    assert [row["customer_email"] for row in body["records"]] == ["cust@example.com"]


def test_a_manager_runs_the_codes_and_reads_every_redemption(promo_shop):
    box = promo_shop
    status, body = box.call("maria", "POST", "/collections/promotions/records",
                            {"code": "SPRING", "kind": "percent", "value": "15"})
    assert status == 201, body
    status, body = box.call("maria", "PUT", f"/collections/promotions/records/{box.promotion}",
                            {"is_active": "false"})
    assert status == 200, body
    status, body = box.call("maria", "GET", "/collections/promotion_redemptions/records")
    assert status == 200 and len(body["records"]) == 2, body


def test_the_withdrawn_promotion_grants_are_retracted():
    retracted = _retracted("app-promotions")
    assert {"effect": "allow", "principal": "registered", "actions": ["create", "read", "update"],
            "collection": "promotions"} in retracted
    assert {"effect": "allow", "principal": "registered", "actions": ["read"],
            "collection": "promotion_redemptions"} in retracted


# -- 5. app-returns: a buyer's link is a guest's credential -------------------

TRACK_TOKEN = "track-me-token-abcdefghijklmnop"


@pytest.fixture()
def shipped_order():
    with Sandbox(["app-shop", "app-returns", "app-shipping"]) as box:
        box.add_user("mallory")
        box.add_user("maria", roles=["manager"])
        base = box.data_dir
        # A guest checkout's order: owned by the shop, opened by its token.
        object_records.create_collection_record(
            "orders", {"id": "ord-1", "number": "SO-1", "customer_name": "Ada",
                       "customer_email": "ada@example.test", "status": "shipped",
                       "portal_token": TRACK_TOKEN, "owner_id": "shop"},
            base_dir=base, preserve_read_only=True)
        object_records.create_collection_record(
            "order_lines", {"id": "line-1", "order_id": "ord-1", "description": "Mug",
                            "quantity": "2", "unit_price_cents": "1200", "owner_id": "shop"},
            base_dir=base)
        object_records.create_collection_record(
            "shipments", {"id": "shp-1", "order_id": "ord-1", "direction": "outbound",
                          "status": "delivered", "owner_id": "shop"}, base_dir=base)
        object_records.create_collection_record(
            "shipment_lines", {"id": "sl-1", "shipment_id": "shp-1",
                               "order_line_id": "line-1", "quantity": "2",
                               "owner_id": "shop"}, base_dir=base)
        yield box


def _authorize(box, user, **extra):
    return box.call(user, "POST", "/objects/action_authorize_return",
                    {"order_id": "ord-1", "reason": "damaged",
                     "lines": [{"order_line_id": "line-1", "quantity": "1"}], **extra})


def _rmas(box):
    return object_records.read_collection_records("return_authorizations",
                                                  base_dir=box.data_dir)


def test_a_signed_in_stranger_holding_the_buyers_link_cannot_authorize_a_return(shipped_order):
    """mallory, signed in, with the buyer's tracking-link token: 200, an RMA
    authorized, and authorized_by=mallory -- her name in the field that says
    which human agreed to spend the shop's money."""
    box = shipped_order
    status, body = _authorize(box, "mallory", token=TRACK_TOKEN)
    assert status == 404, body
    assert _rmas(box) == []
    # The page holds the same line, and says how the real buyer gets in.
    status, page = box.call("mallory", "GET", f"/objects/site_return_form?order_id=ord-1&token={TRACK_TOKEN}")
    assert "Mug" not in str(page) and "sign out" in str(page)


def test_staff_authorize_and_a_guest_with_the_link_is_named_by_nobody(shipped_order):
    """The guest path (the public form, signed out, with the link) still
    authorizes, and leaves authorized_by blank rather than naming the
    order's owner as if the shop had agreed; whoever may update the order
    (here an admin) still authorizes signed in."""
    box = shipped_order
    status, page = box.call("anon", "POST", "/objects/site_return_form",
                            {"order_id": "ord-1", "token": TRACK_TOKEN,
                             "reason": "damaged", "qty_line-1": "1"})
    assert status == 200, page
    rmas = _rmas(box)
    assert len(rmas) == 1 and rmas[0]["status"] == "authorized"
    assert rmas[0]["authorized_by"] == ""
    status, body = _authorize(box, "admin")
    assert status == 200, body


# -- survey: app-payments: a customer cannot pay their own bill by saying so ---

def test_a_customer_cannot_record_a_payment_against_their_own_invoice(paid_customer):
    """The invoice checkout or the biller raises is the customer's, so the
    pointer check passed and a 'received' cash payment from the customer
    was 201: the status handler marks the invoice paid and app-shop ships."""
    box = paid_customer
    status, body = box.call("admin", "POST", "/collections/invoices/records",
                            {"number": "INV-2", "customer_name": "Cust", "status": "sent",
                             "total_cents": "7000", "owner_id": "cust"})
    assert status == 201
    invoice = body["record"]["id"]
    status, body = box.call("cust", "POST", "/collections/payments/records",
                            {"invoice_id": invoice, "amount_cents": "7000",
                             "received_on": "2026-11-01", "method": "cash"})
    assert status == 403, body
    status, body = box.call("cust", "PUT", f"/collections/payments/records/{box.payment}",
                            {"notes": "paid twice really"})
    assert status == 403, body
    status, body = box.call("cust", "GET", f"/collections/payments/records/{box.payment}")
    assert status == 200 and body["record"]["amount_cents"] == "5000"


def test_staff_record_and_bounce_a_customers_payment(paid_customer):
    """The bounce was guarded on owner_id = $user_id, which refused staff on
    a payment the customer owns."""
    box = paid_customer
    status, body = box.call("maria", "PUT", f"/collections/payments/records/{box.payment}",
                            {"status": "bounced"})
    assert status == 200 and body["record"]["status"] == "bounced", body
    status, body = box.call("admin", "POST", "/collections/invoices/records",
                            {"number": "INV-3", "customer_name": "Cust", "status": "sent",
                             "total_cents": "3000", "owner_id": "cust"})
    status, body = box.call("maria", "POST", "/collections/payments/records",
                            {"invoice_id": body["record"]["id"], "amount_cents": "3000",
                             "received_on": "2026-11-03", "method": "cash"})
    assert status == 201, body


# -- survey: app-billing wallets: the holder sets their top-up, not the money --

@pytest.fixture()
def wallet_holder():
    with Sandbox(["app-billing"]) as box:
        box.add_user("cust")
        status, body = box.call("admin", "POST", "/collections/wallets/records",
                                {"kind": "balance", "owner_id": "cust",
                                 "stripe_customer_id": "cus_CUST",
                                 "payment_method_ref": "pm_CUST"})
        assert status == 201, body
        box.wallet = body["record"]["id"]
        yield box


def test_a_wallet_holder_cannot_repoint_its_card_denomination_or_kind(wallet_holder):
    """The registered update grant let the holder point stripe_customer_id and
    payment_method_ref at another customer's saved card (which the replenish
    handler charges off-session into THIS wallet), restate the balance in
    another denomination, or make it a bearer gift card."""
    box = wallet_holder
    path = f"/collections/wallets/records/{box.wallet}"
    for change in ({"stripe_customer_id": "cus_VICTIM"}, {"payment_method_ref": "pm_VICTIM"},
                   {"denomination_id": "anything"}, {"kind": "gift_card"},
                   {"code": "GIFT-1234"}):
        status, body = box.call("cust", "PUT", path, change)
        assert status == 403, (change, body)
    record = box.call("admin", "GET", path)[1]["record"]
    assert (record["stripe_customer_id"], record["payment_method_ref"], record["kind"]) == (
        "cus_CUST", "pm_CUST", "balance")


def test_a_wallet_holder_still_sets_their_own_auto_top_up(wallet_holder):
    box = wallet_holder
    status, body = box.call("cust", "PUT", f"/collections/wallets/records/{box.wallet}",
                            {"auto_replenish_enabled": "true",
                             "auto_replenish_threshold_minor": "500",
                             "auto_replenish_amount_minor": "2000",
                             "auto_replenish_monthly_cap_minor": "4000"})
    assert status == 200, body
