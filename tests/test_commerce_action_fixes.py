"""Pins for the commerce-action fixes of 2026-11-28 that the findings files
do not already cover: the fail-closed reads added alongside them, and the
legitimate shapes the new caps must still allow.

The reproductions themselves live in tests/test_findings_actions.py (and
tests/test_findings_money_gates.py); the races are raced for real, with
threads, in tests/test_commerce_action_races.py.
"""

import pytest

import object_records
import test_findings_actions as tfa
import test_receiving as trc
import test_returns as tr
import test_tracking as ttr


def _break_reads(monkeypatch, *collections):
    real = object_records.read_collection_records

    def broken(collection, *a, **k):
        if collection in collections:
            raise OSError(f"simulated unreadable {collection}")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "read_collection_records", broken)
    return real


# --- receive_goods --------------------------------------------------------------

@pytest.mark.parametrize("unreadable", ["receipts", "receipt_lines"])
def test_receive_goods_refuses_when_what_was_received_cannot_be_read(
        tmp_path, monkeypatch, unreadable):
    """Read as empty, an unreadable history says nothing has arrived, and the
    whole PO is received (and shelved) a second time."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    first = trc.receive(root, order_id="po-1")
    assert first["ok"] and first["lines"] == 1

    real = _break_reads(monkeypatch, unreadable)
    second = trc.receive(root, order_id="po-1")
    monkeypatch.setattr(object_records, "read_collection_records", real)

    assert second["status"] == 503, second
    assert len(trc.receipt_lines(data_dir)) == 1


def test_two_entries_for_one_po_line_may_still_add_up_to_what_was_ordered(
        tmp_path, monkeypatch):
    """The running cap refuses the excess, not the shape: 4 + 6 of 10 is a
    perfectly good (if oddly typed) delivery."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    result = trc.receive(root, order_id="po-1", lines=[
        {"order_line_id": "po-line-1", "quantity_received": "4"},
        {"order_line_id": "po-line-1", "quantity_received": "6"}])
    assert result["ok"], result
    assert sum(float(r["quantity_received"])
               for r in trc.receipt_lines(data_dir)) == 10


def test_the_over_receive_report_counts_what_earlier_entries_claimed(
        tmp_path, monkeypatch):
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    result = trc.receive(root, order_id="po-1", lines=[
        {"order_line_id": "po-line-1", "quantity_received": "8"},
        {"order_line_id": "po-line-1", "quantity_received": "8"}])
    assert result["status"] == 409
    assert result["over_receive"] == [{
        "order_line_id": "po-line-1", "description": result["over_receive"][0]["description"],
        "ordered": "10", "already_received": "8", "asked_for": "8",
        "would_make": "16"}]
    assert trc.receipt_lines(data_dir) == []


# --- authorize_return -----------------------------------------------------------

def test_two_entries_for_one_order_line_may_still_add_up_to_what_shipped(
        tmp_path, monkeypatch):
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    result = tr.authorize(root, order_id="ord-1", reason="damaged", lines=[
        {"order_line_id": "line-1", "quantity": "1"},
        {"order_line_id": "line-1", "quantity": "2"}])
    assert result["ok"], result
    returned = [r for r in tr.shipment_lines(data_dir)
                if r["shipment_id"] == result["shipment_id"]]
    assert sum(float(r["quantity"]) for r in returned) == 3


# --- disposition_return ---------------------------------------------------------

def _received(tmp_path, monkeypatch, **kwargs):
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch, **kwargs)
    created = tr.authorized_return(root, lines=[
        {"order_line_id": "line-1", "quantity": "3"}])
    assert created["ok"], created
    tr.receive(data_dir, created["shipment_id"])
    line_id = tr.shipment_lines(data_dir, created["shipment_id"])[0]["id"]
    return data_dir, root, created, line_id


def test_disposition_refuses_when_the_rma_cannot_be_read(tmp_path, monkeypatch):
    """No RMA is a path this action allows, so an unreadable RMA collection
    must not be read as one: the RMA may say declined."""
    data_dir, root, created, line_id = _received(tmp_path, monkeypatch)
    real = _break_reads(monkeypatch, "return_authorizations")
    result = tr.disposition(root, shipment_id=created["shipment_id"], refund="full",
                            lines=[{"shipment_line_id": line_id,
                                    "disposition": "restock", "quantity": "3"}])
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert result["status"] == 503, result
    assert tr.refunds(data_dir) == [] and tr.moves(data_dir, "return") == []


@pytest.mark.parametrize("unreadable", ["stock_moves", "shipment_lines", "payments"])
def test_disposition_refuses_when_what_it_decides_from_cannot_be_read(
        tmp_path, monkeypatch, unreadable):
    """An unreadable stock ledger read as "stock is not installed", and the
    return was closed with its moves silently missing -- the one outcome
    the module docstring says it must refuse, because a dispositioned
    parcel never comes back for a second pass. Unreadable lines or
    payments read as "no such line" and "no payment", which refused with
    words that were not true."""
    data_dir, root, created, line_id = _received(tmp_path, monkeypatch)
    real = _break_reads(monkeypatch, unreadable)
    result = tr.disposition(root, shipment_id=created["shipment_id"], refund="full",
                            lines=[{"shipment_line_id": line_id,
                                    "disposition": "restock", "quantity": "3"}])
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert result["status"] == 503, result
    assert unreadable in result["error"]
    assert tr.refunds(data_dir) == [] and tr.moves(data_dir, "return") == []
    parcel = object_records.get_collection_record(
        "shipments", created["shipment_id"], base_dir=data_dir)
    assert parcel["status"] == "received" and parcel["action_claim"] == ""


def test_a_requested_rma_that_was_never_granted_is_not_dispositioned(
        tmp_path, monkeypatch):
    data_dir, root, created, line_id = _received(tmp_path, monkeypatch)
    # authorized -> requested is not a legal move, so replace the row with
    # the one the return form would have written.
    rma = object_records.get_collection_record(
        "return_authorizations", created["return_id"], base_dir=data_dir)
    object_records.delete_collection_record(
        "return_authorizations", created["return_id"], base_dir=data_dir)
    object_records.create_collection_record(
        "return_authorizations", {**{k: v for k, v in rma.items()
                                     if k not in ("created_at", "updated_at")},
                                  "status": "requested"}, base_dir=data_dir)
    result = tr.disposition(root, shipment_id=created["shipment_id"], refund="full",
                            lines=[{"shipment_line_id": line_id,
                                    "disposition": "restock", "quantity": "3"}])
    assert result["status"] == 409 and result["status_of_return"] == "requested"
    assert tr.refunds(data_dir) == []


def test_one_line_split_between_restock_and_dispose_moves_both_halves(
        tmp_path, monkeypatch):
    """Three mugs back: two fine, one broken. Each half is its own move, and
    the full refund prices the line once, for all three."""
    data_dir, root, created, line_id = _received(tmp_path, monkeypatch)
    result = tr.disposition(root, shipment_id=created["shipment_id"], refund="full",
                            lines=[{"shipment_line_id": line_id,
                                    "disposition": "restock", "quantity": "2"},
                                   {"shipment_line_id": line_id,
                                    "disposition": "dispose", "quantity": "1"}])
    assert result["ok"], result
    assert result["moved"] == 2
    assert result["refund_cents"] == "3600"
    reasons = sorted(m["reason"] for m in tr.moves(data_dir) if "returns/" in m["reference"])
    assert reasons == ["return", "waste"]


def test_two_entries_naming_the_same_line_and_disposition_are_one_move(
        tmp_path, monkeypatch):
    data_dir, root, created, line_id = _received(tmp_path, monkeypatch)
    entry = {"shipment_line_id": line_id, "disposition": "restock", "quantity": "1"}
    result = tr.disposition(root, shipment_id=created["shipment_id"], refund="full",
                            lines=[entry, dict(entry)])
    assert result["ok"], result
    restocked = [m for m in tr.moves(data_dir) if "returns/" in m["reference"]]
    assert len(restocked) == 1 and float(restocked[0]["quantity"]) == 2
    assert result["refund_cents"] == "2400"


def test_a_partial_return_of_a_discounted_line_refunds_the_discounted_units(
        tmp_path, monkeypatch):
    """Two of three 20%-off mugs back: 2 x 960, priced by object_lines."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "order_lines", "line-1", {"discount_bps": "2000", "line_total_cents": "2880"},
        base_dir=data_dir, actor="test")
    created = tr.authorized_return(root, lines=[
        {"order_line_id": "line-1", "quantity": "2"}])
    tr.receive(data_dir, created["shipment_id"])
    result = tr.dispositioned(root, data_dir, created, refund="full", quantity="2")
    assert result["ok"] and result["refund_cents"] == "1920", result


# --- buy_label with a PAID carrier (the stub from test_findings_actions) --------

def test_after_an_unknown_outcome_the_next_click_is_refused_until_replace(
        tmp_path, monkeypatch):
    data_dir, root, purchases = tfa.paid_carrier_shop(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKECO_RAISE_AFTER_PURCHASE", "1")
    first = ttr.buy_label(root, shipment_id="shp-1")
    assert first["status"] == 502 and first["outcome"] == "unknown"
    assert ttr.read(data_dir)["label_purchase"].startswith("unknown ")

    monkeypatch.delenv("FAKECO_RAISE_AFTER_PURCHASE")
    again = ttr.buy_label(root, shipment_id="shp-1")
    assert again["status"] == 409 and "check with the carrier" in again["error"].lower()
    assert purchases() == 1

    # Somebody checked with the carrier and decided to buy again.
    replaced = ttr.buy_label(root, shipment_id="shp-1", replace=True)
    assert replaced["ok"] and purchases() == 2
    assert ttr.read(data_dir)["label_purchase"] == ""
    assert ttr.read(data_dir)["tracking_number"] == "PAID-2"


def test_replace_buys_a_second_paid_label_on_purpose(tmp_path, monkeypatch):
    data_dir, root, purchases = tfa.paid_carrier_shop(tmp_path, monkeypatch)
    assert ttr.buy_label(root, shipment_id="shp-1")["ok"]
    refused = ttr.buy_label(root, shipment_id="shp-1")
    assert refused["status"] == 409 and refused["tracking_number"] == "PAID-1"
    assert ttr.buy_label(root, shipment_id="shp-1", replace="true")["ok"]
    assert purchases() == 2 and ttr.read(data_dir)["tracking_number"] == "PAID-2"


def test_a_carrier_that_says_no_releases_the_claim(tmp_path, monkeypatch):
    """ok=false is the connector's own word that nothing was bought, so the
    next click may try again without `replace`."""
    data_dir, root, purchases = tfa.paid_carrier_shop(tmp_path, monkeypatch)
    real = ttr.read(data_dir)
    assert real["label_purchase"] == ""
    connector = tmp_path / "carrier-packages" / "app-fakeco" / "connectors" / "fakeco.py"
    connector.write_text(connector.read_text().replace(
        "    n = _spend()\n",
        "    if os.environ.get('FAKECO_DECLINE'):\n"
        "        return {'ok': False, 'error': 'address not served'}\n"
        "    n = _spend()\n"))
    monkeypatch.setenv("FAKECO_DECLINE", "1")
    declined = ttr.buy_label(root, shipment_id="shp-1")
    assert declined["status"] == 502 and purchases() == 0
    assert ttr.read(data_dir)["label_purchase"] == ""
    monkeypatch.delenv("FAKECO_DECLINE")
    assert ttr.buy_label(root, shipment_id="shp-1")["ok"] and purchases() == 1


# --- stripe_checkout (transport stubbed by the findings helper) -----------------

def test_unreadable_refunds_do_not_become_an_open_balance_either(tmp_path, monkeypatch):
    tfa.stripe_shop(tmp_path, monkeypatch)
    real = _break_reads(monkeypatch, "refunds")
    result, calls = tfa.stripe_checkout_call(monkeypatch)
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert result["status"] == 503 and calls == []


def test_a_part_payment_gets_a_fresh_session_for_what_is_left(tmp_path, monkeypatch):
    data_dir = tfa.stripe_shop(tmp_path, monkeypatch)
    first, calls1 = tfa.stripe_checkout_call(monkeypatch)
    object_records.create_collection_record(
        "payments", {"id": "p-part", "invoice_id": "inv-1", "amount_cents": "1000",
                     "method": "card", "received_on": "2026-07-10",
                     "status": "received", "owner_id": "dan"}, base_dir=data_dir)
    second, calls2 = tfa.stripe_checkout_call(monkeypatch)
    assert first["amount_cents"] == 250000 and second["amount_cents"] == 249000
    assert (calls1[0]["headers"]["Idempotency-Key"]
            != calls2[0]["headers"]["Idempotency-Key"])


# --- resolve_dispute ------------------------------------------------------------

import test_disputes as td   # noqa: E402


def _entries_for(data_dir, dispute_id):
    return [e for e in td.entries(data_dir)
            if e.get("generated_from") == f"disputes/{dispute_id}"]


def test_a_credit_up_to_what_was_paid_is_issued(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    result = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                        amount_cents="3600")
    assert result["ok"], result
    assert [e["amount_minor"] for e in _entries_for(data_dir, "dis-1")] == ["3600"]
    assert td.disputes(data_dir)[0]["resolution_claim"] == ""


def test_the_credit_ceiling_subtracts_refunds_and_other_disputes_credits(
        tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    td.dispute(data_dir, "dis-2")
    assert td.resolve(root, dispute_id="dis-2", resolution_kind="refund",
                      amount_cents="1000")["ok"]
    td.dispute(data_dir, "dis-3")
    assert td.resolve(root, dispute_id="dis-3", resolution_kind="credit",
                      amount_cents="2000")["ok"]

    refused = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                         amount_cents="601")
    assert refused["status"] == 409 and refused["ceiling_cents"] == "600", refused
    assert _entries_for(data_dir, "dis-1") == []
    # Refused means unclaimed: the operator can simply ask for less.
    assert td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                      amount_cents="600")["ok"]


def test_an_admin_may_knowingly_credit_more_than_was_paid(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    admin = {"user_id": "boss", "roles": ["admin"]}
    refused = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                         amount_cents="5000", _identity=admin)
    assert refused["status"] == 409, "an admin still has to say so"
    owner_flag = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                            amount_cents="5000", over_ceiling="true")
    assert owner_flag["status"] == 409, "the flag is an admin's, not the owner's"
    granted = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                         amount_cents="5000", over_ceiling="true", _identity=admin)
    assert granted["ok"], granted


def test_a_credit_on_an_unpaid_order_is_refused(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    object_records.update_collection_record(
        "payments", "pay-1", {"status": "bounced"}, base_dir=data_dir, actor="test")
    refused = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                         amount_cents="100")
    assert refused["status"] == 409 and refused["ceiling_cents"] == "0"


def test_a_live_claim_refuses_and_a_dead_one_is_taken_over(tmp_path, monkeypatch):
    from datetime import datetime, timedelta, timezone
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    now = datetime.now(timezone.utc)

    def hold(when):
        object_records.update_collection_record(
            "disputes", "dis-1",
            {"resolution_claim": f"other {when.isoformat(timespec='seconds')}"},
            base_dir=data_dir, actor="test", preserve_read_only=True)

    hold(now)
    busy = td.resolve(root, dispute_id="dis-1", resolution_kind="refund",
                      amount_cents="1200")
    assert busy["status"] == 409 and busy["code"] == "in_progress"
    assert td.refunds(data_dir) == []

    hold(now - timedelta(minutes=30))     # the request that held it died
    done = td.resolve(root, dispute_id="dis-1", resolution_kind="refund",
                      amount_cents="1200")
    assert done["ok"] and len(td.refunds(data_dir)) == 1


# --- checkout: a session token that outlives its first cart ---------------------

def _second_basket_on_one_token(tmp_path, monkeypatch):
    """action_cart opens a NEW cart for a token whose cart was checked out,
    so a shopper who buys, keeps browsing and buys again has two carts on
    one token: the old one checked out, the new one open."""
    data_dir, root = tfa.shop(tmp_path, monkeypatch)
    tfa.add_to_cart(root, "tok-1")
    first = tfa.checkout(root, "tok-1")
    assert first["ok"] and not first.get("duplicate")
    tfa.add_to_cart(root, "tok-1", "2")
    carts = tfa.rows(data_dir, "carts")
    assert len(carts) == 2 and {c["session_token"] for c in carts} == {"tok-1"}
    return data_dir, root, first


def test_a_retried_second_checkout_names_the_second_order_not_the_first(
        tmp_path, monkeypatch):
    """The retry (a reload, a double click landing after the first finished)
    used to be answered with the FIRST cart on the token that had a claim,
    which is the older purchase: the shopper was shown, and sent to pay,
    an order they had already paid."""
    data_dir, root, first = _second_basket_on_one_token(tmp_path, monkeypatch)
    second = tfa.checkout(root, "tok-1")
    assert second["ok"] and not second.get("duplicate")
    assert second["order_id"] != first["order_id"]

    retry = tfa.checkout(root, "tok-1")
    assert retry["duplicate"] is True
    assert retry["order_id"] == second["order_id"], (retry, first, second)
    assert len(tfa.rows(data_dir, "orders")) == 2


def test_a_click_during_the_second_checkout_names_the_one_being_written(
        tmp_path, monkeypatch):
    """While the second basket is claimed (its order is being written), the
    overlapping click must be told about THAT order, not the old one."""
    data_dir, root, first = _second_basket_on_one_token(tmp_path, monkeypatch)
    basket = next(c for c in tfa.rows(data_dir, "carts") if c["status"] == "open")
    object_records.update_collection_record(
        "carts", basket["id"], {"checkout_claim": "order-being-written"},
        base_dir=data_dir, actor="test", preserve_read_only=True)

    overlap = tfa.checkout(root, "tok-1")
    assert overlap["duplicate"] is True
    assert overlap["order_id"] == "order-being-written", (overlap, first)
