"""Reproductions of suspected bugs in ACTION objects.

Source: config-inventory/hooks-actions.md (read-only inventory), then
verified here by running the real action objects against a tmp data dir.

Convention: every test asserts the CORRECT behaviour. A finding that is real
is marked ``xfail(strict=True)`` with the reason it fails today, so the suite
is green now and fails loudly the day it is fixed. A finding that is refuted
is a plain passing test that pins the correct behaviour. Races are made
deterministic by running the second request INSIDE a monkeypatched write of
the first (no threads, no sleeps): the patched call is the exact point between
"read" and "write" at which the interleaving happens.

Nothing here touches the network; external clients are stubbed.
"""

import json
import pathlib
import shutil

import pytest
from conftest import stage_collection

import object_execution
import object_ids
import object_records
import python_object_runtime

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PACKAGES = REPO_ROOT / "packages"
RUNTIME = python_object_runtime.PythonObjectRuntime()


def install(tmp_path, monkeypatch, collections, packages, settings=()):
    """A data dir with the named collections, and ONE object root holding
    every named package's objects (what an installed server looks like)."""
    data_dir = tmp_path / "data"
    for pkg, name in collections:
        stage_collection(data_dir, pkg, name)
    rows = "".join(f"s{i}\t{k}\t{v}\t\n" for i, (k, v) in enumerate(settings))
    stage_collection(data_dir, "app-settings", "app_settings", rows=rows)
    objects_root = tmp_path / "objects"
    for pkg in packages:
        shutil.copytree(PACKAGES / pkg / "objects", objects_root,
                        dirs_exist_ok=True)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(objects_root))
    return data_dir, objects_root


def run(objects_root, object_id, payload, method="POST"):
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            object_id, method=method, payload=payload),
        roots=[objects_root]).result


def rows(data_dir, collection):
    return object_records.read_collection_records(collection, base_dir=data_dir)


def make(data_dir, collection, **fields):
    fields.setdefault("id", object_ids.new_uuid4())
    return object_records.create_collection_record(
        collection, {k: str(v) for k, v in fields.items()}, base_dir=data_dir)


def interleave_once(monkeypatch, collection, fn_name, inner, when=None):
    """Patch object_records.<fn_name>: the first time it is called for
    `collection` (and `when(args, kwargs)` holds), run `inner()` BEFORE
    performing the real call. Returns a list that receives inner()'s result.
    """
    real = getattr(object_records, fn_name)
    seen = []
    state = {"active": False}

    def wrapper(coll, *args, **kwargs):
        if (coll == collection and not state["active"] and not seen
                and (when is None or when(args, kwargs))):
            state["active"] = True
            try:
                seen.append(inner())
            finally:
                state["active"] = False
        return real(coll, *args, **kwargs)

    monkeypatch.setattr(object_records, fn_name, wrapper)
    return seen


# =============================================================================
# 1. checkout
# =============================================================================

SHOP_COLLECTIONS = [
    ("app-shop", "carts"), ("app-shop", "cart_items"),
    ("app-catalog", "products"), ("app-catalog", "locations"),
    ("app-catalog", "stock_moves"), ("app-catalog", "backorders"),
    ("app-orders", "orders"), ("app-orders", "order_lines"),
    ("app-invoices", "invoices"), ("app-invoices", "invoice_lines"),
    ("app-payments", "payments"),
    ("app-billing", "wallets"), ("app-billing", "wallet_entries"),
    ("app-promotions", "promotions"), ("app-promotions", "promotion_redemptions"),
    ("app-pickup", "pickup_slots"),
]
SHOP_PACKAGES = ["app-shop", "app-billing", "app-promotions", "app-pickup",
                 "app-orders"]
TODAY = "2026-06-15"


def shop(tmp_path, monkeypatch):
    data_dir, root = install(tmp_path, monkeypatch, SHOP_COLLECTIONS,
                             SHOP_PACKAGES)
    make(data_dir, "locations", id="loc-shelf", name="Shelf",
         location_type="warehouse", owner_id="shop")
    make(data_dir, "products", id="p1", name="Mug", sku="P1",
         product_type="service", price_cents=1000, currency="USD",
         is_active="true", owner_id="shop")
    return data_dir, root


def add_to_cart(root, token, quantity="1"):
    return run(root, "action_cart", {"session_token": token, "action": "add",
                                     "product_id": "p1", "quantity": quantity})


def checkout(root, token, **payload):
    payload.setdefault("today", TODAY)
    payload.setdefault("customer_email", "buyer@example.test")
    return run(root, "action_checkout", {"session_token": token, **payload})


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: checkout stamps the cart checked_out only AFTER the order, lines "
    "and invoice exist and without expected_rev, so a second submit that read "
    "the cart while it was still open creates a second order and invoice, "
    "see config-inventory/hooks-actions.md"))
def test_two_submits_of_one_cart_create_exactly_one_order(tmp_path, monkeypatch):
    """A double click: submit B reads the cart between submit A's read and
    A's stamp. Both see an open cart. B is run inside A's cart-stamp write."""
    data_dir, root = shop(tmp_path, monkeypatch)
    add_to_cart(root, "tok-1", "2")

    inner = interleave_once(
        monkeypatch, "carts", "update_collection_record",
        lambda: checkout(root, "tok-1"),
        when=lambda a, k: a[1].get("status") == "checked_out")
    first = checkout(root, "tok-1")

    assert first["ok"] is True and inner, "interleave did not fire"
    # Both submits must have been served by the SAME order.
    assert len(rows(data_dir, "orders")) == 1, (
        f"{len(rows(data_dir, 'orders'))} orders, "
        f"{len(rows(data_dir, 'invoices'))} invoices for one cart")
    assert len(rows(data_dir, "invoices")) == 1


def test_a_sequential_resubmit_of_one_cart_is_a_no_op(tmp_path, monkeypatch):
    """The guard that DOES work: a resubmit AFTER the stamp lands is
    answered with the original order (duplicate:true). The bug above is only
    the window before the stamp."""
    data_dir, root = shop(tmp_path, monkeypatch)
    add_to_cart(root, "tok-1")
    first = checkout(root, "tok-1")
    second = checkout(root, "tok-1")
    assert second["duplicate"] is True and second["order_id"] == first["order_id"]
    assert len(rows(data_dir, "orders")) == 1


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: checkout reads pickup_slots.orders_taken, adds one and writes "
    "it with no expected_rev, so two orders booking one window leave "
    "orders_taken=1, see config-inventory/hooks-actions.md"))
def test_pickup_counter_loses_an_update_when_two_orders_book_one_slot(
        tmp_path, monkeypatch):
    """Two different shoppers book the same pickup window. The second order
    is created while the first is between its read of orders_taken and its
    write. orders_taken must end at 2: it is the only record of how many
    orders hold the window."""
    from datetime import datetime, timedelta
    now = datetime(2026, 7, 27, 12, 0, 0)
    data_dir, root = shop(tmp_path, monkeypatch)
    make(data_dir, "pickup_slots", id="s1",
         starts_at=(now + timedelta(minutes=60)).isoformat(),
         ends_at=(now + timedelta(minutes=75)).isoformat(),
         capacity=5, orders_taken=0, is_open="true", location_id="", owner_id="")
    add_to_cart(root, "tok-a")
    add_to_cart(root, "tok-b")
    args = dict(fulfillment_method="pickup", pickup_slot_id="s1",
                now=now.isoformat())

    inner = interleave_once(
        monkeypatch, "pickup_slots", "update_collection_record",
        lambda: checkout(root, "tok-b", **args))
    first = checkout(root, "tok-a", **args)

    assert first["ok"] is True and inner and inner[0]["ok"] is True
    assert len(rows(data_dir, "orders")) == 2
    taken = rows(data_dir, "pickup_slots")[0]["orders_taken"]
    assert taken == "2", f"two orders hold the slot but orders_taken={taken}"




def gift_card_shop(tmp_path, monkeypatch, balance=1000):
    data_dir, root = shop(tmp_path, monkeypatch)
    make(data_dir, "wallets", id="gc1", owner_id="shop", kind="gift_card",
         code="GC-TEST", is_active="true")
    make(data_dir, "wallet_entries", id="seed", wallet_id="gc1",
         amount_minor=balance, kind="topup", owner_id="shop")
    add_to_cart(root, "tok-a")      # 1000 each
    add_to_cart(root, "tok-b")
    return data_dir, root


def balance(data_dir):
    return sum(int(r["amount_minor"]) for r in rows(data_dir, "wallet_entries")
               if r["wallet_id"] == "gc1")


def test_a_gift_card_cannot_be_spent_twice_by_sequential_checkouts(
        tmp_path, monkeypatch):
    """REFUTED in the sequential case: the second checkout is refused by
    hook_wallet_entries (which sums the ledger) and told it owes the lot."""
    data_dir, root = gift_card_shop(tmp_path, monkeypatch)
    a = checkout(root, "tok-a", gift_card_code="GC-TEST")
    b = checkout(root, "tok-b", gift_card_code="GC-TEST")
    assert a["gift_card_applied_cents"] == 1000
    # B's gate already sees an empty card and refuses the code outright.
    assert b["status"] == 409 and "nothing left" in " ".join(b["gift_card_problems"])
    assert balance(data_dir) == 0


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: checkout offers the card from a balance it read earlier and the "
    "wallet hook runs before the write lock, so two checkouts racing on one "
    "card both pass and the balance goes negative (the hook documents this "
    "'known race'), see config-inventory/hooks-actions.md"))
def test_a_gift_card_cannot_be_spent_twice_by_racing_checkouts(
        tmp_path, monkeypatch):
    """Checkout B runs wholly between A's gate and A's debit write."""
    data_dir, root = gift_card_shop(tmp_path, monkeypatch)
    inner = interleave_once(
        monkeypatch, "wallet_entries", "create_collection_record",
        lambda: checkout(root, "tok-b", gift_card_code="GC-TEST"),
        when=lambda a, k: a[0].get("kind") == "debit")
    a = checkout(root, "tok-a", gift_card_code="GC-TEST")
    assert inner and inner[0]["gift_card_applied_cents"] == 1000
    assert a["gift_card_applied_cents"] in (0, 1000)
    assert balance(data_dir) >= 0, f"card balance is {balance(data_dir)}"


# =============================================================================
# 2. confirm_scan
# =============================================================================

def intake(tmp_path, monkeypatch):
    return install(tmp_path, monkeypatch,
                   [("app-intake", "scans"), ("app-finance", "expenses"),
                    ("app-projects", "projects")], ["app-intake"])


def execute(root, object_id, payload, method="POST"):
    """Like run() but returns the whole outcome, so an exception inside the
    object is visible rather than reduced to None."""
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            object_id, method=method, payload=payload),
        roots=[root])


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: confirm_scan creates the expense before the scan transition, "
    "which fails for a scan that is not 'extracted' (e.g. still pending, "
    "amount typed in by hand), so every retry books another expense, "
    "see config-inventory/hooks-actions.md"))
def test_retrying_confirm_on_a_scan_that_cannot_transition_books_one_expense(
        tmp_path, monkeypatch):
    """The scan is still `pending` (the reader has not run) and the person
    types the amount in. The expense is written; the pending -> confirmed
    transition is illegal. Whatever the response, a retry must not add a
    second expense for the same scan."""
    data_dir, root = intake(tmp_path, monkeypatch)
    make(data_dir, "scans", id="sc1", filename="r.png", status="pending",
         owner_id="dana", source="web", category_hint="receipt")
    payload = {"scan_id": "sc1", "amount_cents": "1079",
               "description": "Lunch", "incurred_on": "2026-06-15"}

    outcomes = [execute(root, "action_confirm_scan", payload) for _ in range(3)]

    scan = rows(data_dir, "scans")[0]
    n = len(rows(data_dir, "expenses"))
    assert scan["status"] == "pending" and scan["confirmed_record"] == "", (
        "precondition: the scan transition did not happen")
    assert all((not o.ok) and "cannot move from 'pending' to 'confirmed'"
               in o.error.message for o in outcomes), (
        "precondition: every attempt fails on the scan transition")
    assert n == 1, f"{n} expenses for one scan after 3 attempts"


# =============================================================================
# 3. disposition_return
# =============================================================================
# The scenario builders (a shop that sold three mugs, was paid, and got a
# parcel back) are the ones tests/test_returns.py already uses; reuse them so
# this file cannot drift from how the package is really installed.

import test_returns as tr   # noqa: E402


def a_return(tmp_path, monkeypatch, **kwargs):
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch, **kwargs)
    created = tr.authorized_return(root)
    assert created["ok"], created
    tr.receive(data_dir, created["shipment_id"])
    return data_dir, root, created


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: disposition_return prices a full refund as floor(qty x "
    "unit_price) and ignores order_lines.discount_bps, so a 20%-discounted "
    "line is refunded at full price, see config-inventory/hooks-actions.md"))
def test_full_refund_of_a_discounted_line_is_what_was_paid(tmp_path, monkeypatch):
    """3 mugs at 1200 with a 20% line discount: the customer paid 2880 (960
    each). Returning one mug must refund 960, not 1200."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "order_lines", "line-1",
        {"discount_bps": "2000", "line_total_cents": "2880"},
        base_dir=data_dir, actor="test")
    object_records.update_collection_record(
        "payments", "pay-1", {"amount_cents": "2880"},
        base_dir=data_dir, actor="test")
    created = tr.authorized_return(root)
    tr.receive(data_dir, created["shipment_id"])

    result = tr.dispositioned(root, data_dir, created, refund="full")
    assert result["ok"] is True
    assert result["refund_cents"] == "960", (
        f"refunded {result['refund_cents']} for a unit that cost 960")


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: disposition_return ignores order_lines.modifier_cents, so a line "
    "sold at unit price + modifier is refunded at the bare unit price, see "
    "config-inventory/hooks-actions.md"))
def test_full_refund_of_a_line_with_a_modifier_includes_the_modifier(
        tmp_path, monkeypatch):
    """A latte at 1200 with oat milk +60 is sold at 1260. Refunding the
    return gives back 1260 (or the customer is short-changed 60)."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    object_records.update_collection_record(
        "order_lines", "line-1",
        {"modifier_cents": "60", "line_total_cents": "3780"},
        base_dir=data_dir, actor="test")
    object_records.update_collection_record(
        "payments", "pay-1", {"amount_cents": "3780"},
        base_dir=data_dir, actor="test")
    created = tr.authorized_return(root)
    tr.receive(data_dir, created["shipment_id"])

    result = tr.dispositioned(root, data_dir, created, refund="full")
    assert result["ok"] is True
    assert result["refund_cents"] == "1260", result["refund_cents"]


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: disposition_return accepts the same shipment_line_id twice in "
    "one request, each entry passes the came-back cap alone, and the full "
    "refund is priced per entry, so one returned unit is refunded twice, see "
    "config-inventory/hooks-actions.md"))
def test_a_duplicated_shipment_line_does_not_double_the_refund(
        tmp_path, monkeypatch):
    """One mug came back (shipment line quantity 1). The request names that
    line twice. Money may go back for one mug (1200) at most."""
    data_dir, root, created = a_return(tmp_path, monkeypatch)
    line_id = tr.shipment_lines(data_dir, created["shipment_id"])[0]["id"]
    entry = {"shipment_line_id": line_id, "disposition": "restock",
             "quantity": "1"}
    result = tr.disposition(root, shipment_id=created["shipment_id"],
                            lines=[entry, dict(entry)], refund="full")

    refunded = sum(int(r["amount_cents"]) for r in tr.refunds(data_dir))
    # either refused, or refunded once; never 2400 for a 1200 mug
    assert result.get("status") == 409 or refunded <= 1200, (
        f"refunded {refunded} for one returned unit worth 1200; "
        f"stock moves written: {len(tr.moves(data_dir, 'return'))}")


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: disposition_return never checks the RMA status, so a return "
    "that was declined (suspected fraud) after the parcel was authorised is "
    "still refunded and restocked, see config-inventory/hooks-actions.md"))
def test_a_declined_rma_is_not_refunded(tmp_path, monkeypatch):
    """authorized -> declined is the documented path for 'the return turns
    out to be fraudulent before the parcel arrives'. The parcel then
    arrives. No money may go back against a declined RMA."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    created = tr.authorized_return(root)
    object_records.update_collection_record(
        "return_authorizations", created["return_id"], {"status": "declined"},
        base_dir=data_dir, actor="test")
    tr.receive(data_dir, created["shipment_id"])

    outcome = execute(root, "action_disposition_return", {
        "shipment_id": created["shipment_id"], "refund": "full",
        "lines": [{"shipment_line_id": tr.shipment_lines(
            data_dir, created["shipment_id"])[0]["id"],
            "disposition": "restock", "quantity": "1"}]})
    result = outcome.result or {}
    assert (not outcome.ok) or result.get("status") in (409, 403) , (
        f"declined RMA was dispositioned: {result}")
    assert tr.refunds(data_dir) == []


# =============================================================================
# 4. receive_goods / authorize_return
# =============================================================================

import test_receiving as trc   # noqa: E402


def total_received(data_dir, order_line_id="po-line-1"):
    return sum(int(float(r["quantity_received"]))
               for r in trc.receipt_lines(data_dir)
               if r["order_line_id"] == order_line_id)


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: receive_goods checks each entry against an undecremented "
    "snapshot of what is outstanding, so the same order_line_id listed twice "
    "receives up to twice the ordered quantity, see "
    "config-inventory/hooks-actions.md"))
def test_duplicate_order_line_entries_cannot_receive_more_than_ordered(
        tmp_path, monkeypatch):
    """PO line orders 10. Two entries of 8 each pass the 10 cap alone."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    entry = {"order_line_id": "po-line-1", "quantity_received": "8"}
    result = trc.receive(root, order_id="po-1", lines=[entry, dict(entry)])
    got = total_received(data_dir)
    if result.get("receipt_id"):
        # what the dispatcher does next: the posting handler shelves stock
        trc.post_receipt(root, result["receipt_id"])
    shelved = sum(float(m["quantity"]) for m in trc.purchases(data_dir))
    assert result.get("status") == 409 or (got <= 10 and shelved <= 10), (
        f"ordered 10, receipt lines record {got} received, "
        f"{shelved} units shelved")


def test_a_single_over_receive_is_refused(tmp_path, monkeypatch):
    """The cap itself works for one entry (so the bug above is purely the
    duplicate-entry bypass)."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    result = trc.receive(root, order_id="po-1", lines=[
        {"order_line_id": "po-line-1", "quantity_received": "11"}])
    assert result["status"] == 409 and result["over_receive"]
    assert total_received(data_dir) == 0


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: receive_goods treats an empty or non-list `lines` as 'receive "
    "everything outstanding'; an explicit empty selection (or a garbled "
    "client payload) books the whole purchase order, see "
    "config-inventory/hooks-actions.md"))
@pytest.mark.parametrize("lines", [[], "garbage", {"order_line_id": "po-line-1"}])
def test_an_explicit_but_empty_or_malformed_lines_value_does_not_receive_all(
        tmp_path, monkeypatch, lines):
    """Omitting `lines` is the documented 'one button' default. Sending a
    `lines` value that names nothing usable is not the same request."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    result = trc.receive(root, order_id="po-1", lines=lines)
    assert total_received(data_dir) == 0, (
        f"lines={lines!r} received {total_received(data_dir)} of 10")


def test_omitting_lines_receives_the_whole_order_as_documented(
        tmp_path, monkeypatch):
    """Pins the documented default so the two tests above are about the
    malformed forms only."""
    data_dir, root = trc.stocked_shop(tmp_path, monkeypatch, quantity="10")
    result = trc.receive(root, order_id="po-1")
    assert result["ok"] and total_received(data_dir) == 10


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: authorize_return checks every entry against the same "
    "un-decremented returnable snapshot, so one order line listed twice "
    "authorises up to twice what was shipped, see "
    "config-inventory/hooks-actions.md"))
def test_duplicate_order_line_entries_cannot_authorise_more_than_shipped(
        tmp_path, monkeypatch):
    """3 mugs shipped. Two entries of 3 each pass the cap of 3 alone."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    entry = {"order_line_id": "line-1", "quantity": "3"}
    result = tr.authorize(root, order_id="ord-1", reason="no_longer_wanted",
                          lines=[entry, dict(entry)])
    authorised = sum(int(float(r["quantity"])) for r in tr.shipment_lines(data_dir)
                     if r["order_line_id"] == "line-1"
                     and r["shipment_id"] != "ship-out")
    assert result.get("status") == 409 or authorised <= 3, (
        f"3 shipped, {authorised} authorised to come back")


def test_authorize_return_refuses_an_empty_lines_list(tmp_path, monkeypatch):
    """REFUTED for authorize_return: the inventory said `lines: []` receives
    everything; here it is refused (only receive_goods has that default)."""
    data_dir, root = tr.shop_with_a_return(tmp_path, monkeypatch)
    result = tr.authorize(root, order_id="ord-1", reason="damaged", lines=[])
    assert result["status"] == 409 and result["bad_quantities"]
    assert tr.rmas(data_dir) == []


# =============================================================================
# 5. resolve_dispute
# =============================================================================

import test_disputes as td   # noqa: E402


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: resolve_dispute caps a refund at what the payment can give back "
    "but puts no ceiling at all on a store-credit amount, so a 36.00 order "
    "can be 'resolved' with 999,999.00 of spendable credit, see "
    "config-inventory/hooks-actions.md"))
def test_a_credit_cannot_exceed_what_the_order_was_worth(tmp_path, monkeypatch):
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    td.wallet(data_dir)
    result = td.resolve(root, dispute_id="dis-1", resolution_kind="credit",
                        amount_cents="99999900", note="oops extra zeros")
    credited = sum(int(e["amount_minor"]) for e in td.entries(data_dir))
    assert result.get("status") in (400, 409, 422) and credited <= 3600, (
        f"order was 3600, credit issued: {credited}, result ok={result.get('ok')}")


def test_a_refund_beyond_the_payment_is_refused(tmp_path, monkeypatch):
    """Contrast: the refund path DOES have a ceiling (hook_refunds)."""
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    refused = td.resolve(root, dispute_id="dis-1", resolution_kind="refund",
                         amount_cents="99999900")
    assert refused["status"] == 409 and "exceeds the refundable" in refused["error"]
    assert td.refunds(data_dir) == []


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: resolve_dispute reads the dispute, checks for an existing refund "
    "marker, then writes the refund with no expected_rev; a second resolve "
    "that runs between the check and the write refunds the customer twice, "
    "see config-inventory/hooks-actions.md"))
def test_two_concurrent_resolutions_of_one_dispute_refund_once(
        tmp_path, monkeypatch):
    """B (a double click) runs wholly between A's marker check and A's refund
    write. Both are inside the payment's ceiling, so the ceiling gate passes
    both."""
    data_dir, root = td.shop_with_a_dispute(tmp_path, monkeypatch, cents=3600)
    inner = interleave_once(
        monkeypatch, "refunds", "create_collection_record",
        lambda: td.resolve(root, dispute_id="dis-1", resolution_kind="refund",
                           amount_cents="1200"))
    first = td.resolve(root, dispute_id="dis-1", resolution_kind="refund",
                       amount_cents="1200")
    assert first["ok"] is True and inner and inner[0]["ok"] is True
    total = sum(int(r["amount_cents"]) for r in td.refunds(data_dir))
    assert len(td.refunds(data_dir)) == 1, (
        f"{len(td.refunds(data_dir))} refunds, {total} cents sent back for "
        f"one dispute")


# =============================================================================
# 6. create_shipment fails open
# =============================================================================

import test_shipping as ts   # noqa: E402


def break_reads(monkeypatch, *collections):
    """Make the public read of the named collections raise, as a corrupt or
    locked file would. Writes do not go through this entry point."""
    real = object_records.read_collection_records

    def broken(collection, *a, **k):
        if collection in collections:
            raise OSError(f"simulated unreadable {collection}")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "read_collection_records", broken)
    return real


def test_the_shipment_line_hook_fails_closed_when_history_is_unreadable(
        tmp_path, monkeypatch):
    """Contrast: the generic-path hook refuses with 503 rather than guess."""
    data_dir, root = ts.stocked_shop(tmp_path, monkeypatch, quantity="3")
    first = ts.create_shipment(root, order_id="ord-1")
    assert first["ok"]
    break_reads(monkeypatch, "shipment_lines")
    verdict = ts.hook(root, {"id": object_ids.new_uuid4(),
                             "shipment_id": first["shipment_id"],
                             "order_line_id": "line-1", "quantity": "3"})
    assert verdict["status"] == 503


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: create_shipment swallows a read error on shipments/shipment_lines "
    "and treats it as 'nothing shipped yet', so with an unreadable history it "
    "ships the whole order a second time (the hook it mirrors fails closed "
    "with 503), see config-inventory/hooks-actions.md"))
def test_create_shipment_refuses_when_it_cannot_read_what_already_shipped(
        tmp_path, monkeypatch):
    data_dir, root = ts.stocked_shop(tmp_path, monkeypatch, quantity="3")
    first = ts.create_shipment(root, order_id="ord-1")
    assert first["ok"] and first["lines"] == 1
    before = len(ts.shipment_lines(data_dir))      # 1 line of 3 mugs

    real = break_reads(monkeypatch, "shipment_lines")
    second = ts.create_shipment(root, order_id="ord-1")

    monkeypatch.setattr(object_records, "read_collection_records", real)
    shipped = sum(int(float(r["quantity"])) for r in ts.shipment_lines(data_dir))
    assert second.get("status") in (409, 503) and shipped <= 3, (
        f"order of 3 now has {shipped} units on shipments "
        f"(was {before} line before); second result ok={second.get('ok')}")


# =============================================================================
# 7. reverse_journal / record_count
# =============================================================================

import test_period_locking as tpl   # noqa: E402


def posted_journal_in_q1(data_dir):
    """A balanced posted journal dated 2026-02-10, written BEFORE Q1 closes
    (the normal order of events), then the period is closed."""
    object_records.create_collection_record(
        "fin_journals",
        {"id": "j-q1", "date": "2026-02-10", "description": "Q1 sale",
         "status": "draft", "kind": "standard", "owner_id": "dan"},
        base_dir=data_dir)
    for lid, dr, cr in (("l1", "500", "0"), ("l2", "0", "500")):
        object_records.create_collection_record(
            "fin_journal_lines",
            {"id": lid, "journal_id": "j-q1", "account_id": "acct-cash",
             "debit_cents": dr, "credit_cents": cr, "owner_id": "dan"},
            base_dir=data_dir)
    object_records.update_collection_record(
        "fin_journals", "j-q1", {"status": "posted"}, base_dir=data_dir)
    tpl.close_period(data_dir)       # 2026-01-01 .. 2026-03-31


def test_the_period_gate_does_refuse_a_direct_write_into_a_closed_period(
        tmp_path, monkeypatch):
    """Control for the test below: the hook (the door a form uses) refuses."""
    data_dir = tpl.setup_env(tmp_path, monkeypatch)
    posted_journal_in_q1(data_dir)
    verdict = tpl.journal_hook("create", record={
        "id": "jx", "date": "2026-02-10", "owner_id": "dan"})
    assert verdict["status"] == 409 and "are closed" in verdict["error"]


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: reverse_journal dates the mirror on the original date and "
    "writes it through compose_posted_journal, which bypasses the closed-"
    "period hook, so reversing a journal in a closed period posts INTO the "
    "closed period, see config-inventory/hooks-actions.md"))
def test_reversing_a_journal_in_a_closed_period_does_not_post_into_it(
        tmp_path, monkeypatch):
    data_dir = tpl.setup_env(tmp_path, monkeypatch)
    posted_journal_in_q1(data_dir)
    outcome = execute(PACKAGES / "app-finance" / "objects",
                      "action_reverse_journal",
                      {"journal_id": "j-q1",
                       "_identity": {"user_id": "dan", "roles": []}})
    assert outcome.ok, outcome.error
    result = outcome.result
    mirrors = [j for j in rows(data_dir, "fin_journals")
               if j.get("generated_from") == "reversal:j-q1"]
    refused = result.get("status") in (403, 409)
    in_closed = [m["date"] for m in mirrors if "2026-01-01" <= m["date"] <= "2026-03-31"]
    assert refused or not in_closed, (
        f"mirror journal posted dated {in_closed} inside the closed Q1 "
        f"({result})")


def test_record_count_books_the_variance_journal_with_a_count_row(
        tmp_path, monkeypatch):
    """Happy path pinned: journal and count row agree."""
    import test_cash_counts as tcc
    data_dir = tcc.setup_env(tmp_path, monkeypatch)
    tcc.make_till(data_dir)
    tcc.book_cash(data_dir, 20000)
    result = tcc.count({"value_account_id": tcc.TILL, "counted_minor": 19750,
                        "counted_on": "2026-07-31"})
    assert result["status"] == 200
    assert tcc.counts(data_dir)[0]["journal_id"] == result["journal"]["journal_id"]


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: record_count posts the variance journal BEFORE it writes the "
    "count row, so if the count write fails a posted cash-over/short journal "
    "exists that no count row points at, see config-inventory/hooks-actions.md"))
def test_a_failed_count_write_leaves_no_orphan_journal(tmp_path, monkeypatch):
    import test_cash_counts as tcc
    data_dir = tcc.setup_env(tmp_path, monkeypatch)
    tcc.make_till(data_dir)
    tcc.book_cash(data_dir, 20000)

    real = object_records.create_collection_record

    def failing(collection, *a, **k):
        if collection == "value_account_counts":
            raise OSError("disk full while writing the count row")
        return real(collection, *a, **k)

    monkeypatch.setattr(object_records, "create_collection_record", failing)
    outcome = execute(tcc.BANKING_OBJECTS, "action_record_count", {
        "_identity": {"user_id": "dan"}, "value_account_id": tcc.TILL,
        "counted_minor": 19750, "counted_on": "2026-07-31"})
    monkeypatch.setattr(object_records, "create_collection_record", real)

    assert not outcome.ok and "disk full" in outcome.error.message, (
        "precondition: the caller is told the count failed")
    assert tcc.counts(data_dir) == []
    orphans = [j for j in rows(data_dir, "fin_journals")
               if j.get("generated_from", "").startswith("value_account_counts/")]
    assert orphans == [], (
        f"{len(orphans)} posted journal(s) {[o['generated_from'] for o in orphans]}"
        f" for a count that does not exist; the till's book balance is now "
        f"{sum(int(l['debit_cents'])-int(l['credit_cents']) for l in rows(data_dir,'fin_journal_lines') if l['account_id']==tcc.CASH)}")


# =============================================================================
# 8. resolve_bank_line: NSF with the books mapping gone
# =============================================================================

import test_bank_reconciliation as tbr   # noqa: E402


def _post_payment_journal(payment_id):
    """What the dispatcher does when a payment is created."""
    return object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "system_books", method="EVENT",
            payload={"event": "payments.record.created",
                     "collection": "payments", "record_id": payment_id,
                     "action": "create"}),
        roots=[PACKAGES / "app-payments" / "objects"])


def nsf_shop(tmp_path, monkeypatch):
    data_dir = tbr.setup_env(tmp_path, monkeypatch, settings=(
        ("payments.accounting_basis", "cash"),
        ("payments.journal.cash_account", tbr.CASH),
        ("payments.journal.revenue_account", tbr.REV)))
    tbr.make_invoice(data_dir)
    tbr.make_payment(data_dir, "p1", cents=150000, reference="INV-1001")
    tbr.make_line(data_dir, "L1", amount=-150000, desc="RETURNED ITEM NSF")
    posted = _post_payment_journal("p1")
    assert posted.ok and not posted.result.get("skipped"), posted.result
    assert [j["generated_from"] for j in tbr.journals(data_dir)] == ["payments/p1"]
    return data_dir


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: resolve_bank_line kind=nsf bounces the payment and resolves the "
    "bank line, then returns 200 with journal={'skipped': 'payment accounts "
    "unconfigured'} and NO reversal when the books mapping is missing; the "
    "payment's original journal stays on the books, see "
    "config-inventory/hooks-actions.md"))
def test_nsf_with_no_books_mapping_is_refused_not_a_silent_200(
        tmp_path, monkeypatch):
    """The payment was journaled while the mapping existed. The mapping is
    later gone (basis switched to accrual with no receivable account, or a
    setting cleared). The bounce must either refuse (nothing changed) or book
    the reversal. It must not bounce, resolve and report 200."""
    data_dir = nsf_shop(tmp_path, monkeypatch)
    # basis flips to accrual; no receivable account was ever configured
    settings = rows(data_dir, "app_settings")
    basis = next(s for s in settings if s["key"] == "payments.accounting_basis")
    object_records.update_collection_record(
        "app_settings", basis["id"], {"value": "accrual"},
        base_dir=data_dir, actor="test")

    result = tbr.run_object("action_resolve_bank_line",
                            {"line_id": "L1", "kind": "nsf", "payment_id": "p1"})

    payment = object_records.get_collection_record("payments", "p1",
                                                   base_dir=data_dir)
    reversal = [j for j in tbr.journals(data_dir)
                if j["generated_from"] == "payments/p1:bounced"]
    if result.get("status") == 200:
        assert reversal, (
            f"200 returned, payment is {payment['status']}, bank line "
            f"{tbr.line(data_dir, 'L1')['match_status']}, journal="
            f"{result['journal']}, but no reversal journal exists")
    else:
        assert payment["status"] != "bounced"
        assert tbr.line(data_dir, "L1")["match_status"] != "resolved"


# =============================================================================
# 9. bank statement imports: import row first, lines after
# =============================================================================

import test_bank_import as tbi        # noqa: E402
import test_bank_import_ofx as tbo    # noqa: E402


def fail_nth_write(monkeypatch, collection, nth):
    """Make the nth create of `collection` raise (a crash mid-import); every
    other write, before and after, is real. Returns a restore() callable."""
    real = object_records.create_collection_record
    count = {"n": 0}

    def flaky(coll, *a, **k):
        if coll == collection:
            count["n"] += 1
            if count["n"] == nth:
                raise OSError("simulated crash while writing a statement line")
        return real(coll, *a, **k)

    monkeypatch.setattr(object_records, "create_collection_record", flaky)
    return lambda: monkeypatch.setattr(object_records,
                                       "create_collection_record", real)


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: import_bank_csv writes the import row (with file_hash) before "
    "the lines; a crash after line 1 leaves 1 of 3 lines, and re-importing "
    "the same file is then answered 'already imported' so lines 2 and 3 can "
    "never be loaded, see config-inventory/hooks-actions.md"))
def test_a_crashed_csv_import_can_be_retried_to_completion(tmp_path, monkeypatch):
    data_dir = tbi.setup_env(tmp_path, monkeypatch)
    restore = fail_nth_write(monkeypatch, "bank_lines", 2)
    crashed = execute(tbi.BANKING_OBJECTS, "action_import_bank_csv", {
        "_identity": {"user_id": "dan"}, "bank_account_id": tbi.ACCOUNT,
        "profile_id": tbi.PROFILE, "content": tbi.STATEMENT,
        "opening_balance_cents": 0, "closing_balance_cents": 133265})
    restore()
    assert not crashed.ok and "simulated crash" in crashed.error.message, (
        "precondition: the import crashed mid-way")
    assert len(rows(data_dir, "bank_lines")) == 1, "precondition: partial load"

    retry = tbi.import_statement()
    n = len(rows(data_dir, "bank_lines"))
    assert n == 3, (
        f"after the retry the account has {n} of 3 lines; retry answered "
        f"already_imported={retry.get('already_imported')} "
        f"imported={retry.get('imported')}; import rows: "
        f"{len(rows(data_dir, 'bank_statement_imports'))}")


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: import_ofx writes the import row (with file_hash) before the "
    "lines, so a crash mid-import makes the same file permanently "
    "'already imported' with lines missing, see config-inventory/hooks-actions.md"))
def test_a_crashed_ofx_import_can_be_retried_to_completion(tmp_path, monkeypatch):
    data_dir = tbo.setup_env(tmp_path, monkeypatch)
    restore = fail_nth_write(monkeypatch, "bank_lines", 2)
    crashed = execute(tbo.BANKING_OBJECTS, "action_import_ofx", {
        "_identity": {"user_id": "dan"}, "bank_account_id": tbo.ACCOUNT,
        "content": tbo.JULY})
    restore()
    assert not crashed.ok and "simulated crash" in crashed.error.message
    assert len(rows(data_dir, "bank_lines")) == 1

    retry = tbo.run({"bank_account_id": tbo.ACCOUNT, "content": tbo.JULY})
    n = len(rows(data_dir, "bank_lines"))
    assert n == 2, (
        f"after the retry the account has {n} of 2 lines; retry answered "
        f"already_imported={retry.get('already_imported')}")


# =============================================================================
# 10. buy_label with a PAID carrier (stubbed: no network, no real adapter)
# =============================================================================

import test_tracking as ttr   # noqa: E402

PAID_CARRIER = '''
import os
PROVIDER = "fakeco"

def _spend():
    # the "paid, non-idempotent external call": one line per purchase
    with open(os.environ["FAKECO_LEDGER"], "a") as handle:
        handle.write("purchase\\n")
    with open(os.environ["FAKECO_LEDGER"]) as handle:
        return len(handle.read().split())

def buy_label(shipment, *, base_dir=None, tracking_number="", label_bytes=None,
              label_content_type="", label_filename=""):
    n = _spend()
    if os.environ.get("FAKECO_RAISE_AFTER_PURCHASE"):
        raise RuntimeError("socket closed after the carrier accepted the order")
    return {"ok": True, "tracking_number": f"PAID-{n}", "label_bytes": b"%PDF-fake",
            "label_content_type": "application/pdf"}

def reconcile(record, *, base_dir=None):
    return {"skip": True}
'''


def paid_carrier_shop(tmp_path, monkeypatch):
    data_dir, root = ttr.shop(tmp_path, monkeypatch, provider="fakeco")
    ttr.shipment(data_dir, tracking="")
    packages = tmp_path / "carrier-packages"
    package = packages / "app-fakeco"
    (package / "connectors").mkdir(parents=True)
    (package / "connectors" / "fakeco.py").write_text(PAID_CARRIER)
    (package / "dbbasic-package.json").write_text(json.dumps({
        "id": "app-fakeco", "name": "FakeCo", "version": "1.0.0",
        "connectors": [{"collection": "shipments",
                        "module": "connectors/fakeco.py", "entry": "reconcile"}],
    }))
    ledger = tmp_path / "fakeco-ledger.txt"
    monkeypatch.setenv("DBBASIC_PACKAGES_DIR", str(packages))
    monkeypatch.setenv("FAKECO_LEDGER", str(ledger))

    def purchases():
        return len(ledger.read_text().split()) if ledger.exists() else 0
    return data_dir, root, purchases


def test_a_paid_label_is_bought_and_recorded_once(tmp_path, monkeypatch):
    """Pinned: the happy path through the stubbed paid carrier."""
    data_dir, root, purchases = paid_carrier_shop(tmp_path, monkeypatch)
    result = ttr.buy_label(root, shipment_id="shp-1")
    assert result["ok"] and result["tracking_number"] == "PAID-1"
    assert purchases() == 1
    assert ttr.read(data_dir)["tracking_number"] == "PAID-1"


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: buy_label has no guard against a shipment that already holds a "
    "label from a paid carrier, so a double click buys (and is billed for) a "
    "second label; the re-buy is deliberate only for the manual carrier, see "
    "config-inventory/hooks-actions.md"))
def test_a_double_click_does_not_buy_a_second_paid_label(tmp_path, monkeypatch):
    data_dir, root, purchases = paid_carrier_shop(tmp_path, monkeypatch)
    ttr.buy_label(root, shipment_id="shp-1")
    ttr.buy_label(root, shipment_id="shp-1")
    assert purchases() == 1, (
        f"{purchases()} paid purchases for one shipment; tracking number now "
        f"{ttr.read(data_dir)['tracking_number']!r}")


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: when the paid buy() raises after the carrier accepted the order, "
    "buy_label returns a bare 502 with nothing recorded and no warning that "
    "the purchase may have completed, so the next click buys again, see "
    "config-inventory/hooks-actions.md"))
def test_a_failure_after_a_paid_call_is_not_presented_as_a_clean_retry(
        tmp_path, monkeypatch):
    data_dir, root, purchases = paid_carrier_shop(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKECO_RAISE_AFTER_PURCHASE", "1")
    first = ttr.buy_label(root, shipment_id="shp-1")
    assert first["status"] == 502 and purchases() == 1, (
        "precondition: the carrier took the order, the connector then raised")
    assert ttr.read(data_dir)["tracking_number"] == ""

    message = first["error"].lower()
    assert any(w in message for w in ("may have", "might have", "check with",
                                      "verify", "already been charged",
                                      "do not retry")), (
        f"error gives the operator no hint that money may have been spent: "
        f"{first['error']!r}")


# =============================================================================
# 11. stripe_checkout (transport stubbed: no network)
# =============================================================================

import json as _json                    # noqa: E402
import object_stripe                    # noqa: E402
import test_stripe_wiring as tsw        # noqa: E402


_REAL_CREATE_SESSION = object_stripe.create_checkout_session


def stripe_checkout_call(monkeypatch, token="tok-abcdefghijklmnop"):
    """Run the action with Stripe's transport replaced; returns (result,
    calls) where calls carries the headers actually sent."""
    calls = []

    def fake_transport(url, data, headers, method):
        calls.append({"url": url, "headers": dict(headers)})
        return 200, _json.dumps({"id": "cs_new",
                                 "url": "https://checkout.stripe.com/pay/x"}).encode()

    monkeypatch.setattr(
        object_stripe, "create_checkout_session",
        lambda config, **kw: _REAL_CREATE_SESSION(
            config, transport=fake_transport, **kw))
    result = object_execution.execute_object(
        RUNTIME,
        object_execution.ObjectExecutionRequest(
            "action_stripe_checkout", method="POST", payload={"token": token}),
        roots=[tsw.PAYMENTS_OBJECTS]).result
    return result, calls


def stripe_shop(tmp_path, monkeypatch, *, paid_cents=0):
    data_dir = tsw.setup_env(tmp_path, monkeypatch)
    object_records.create_collection_record(
        "app_settings", {"id": "s1", "key": "portal.base_url",
                         "value": "https://books.example"}, base_dir=data_dir)
    if paid_cents:
        object_records.create_collection_record(
            "payments", {"id": "p-full", "invoice_id": "inv-1",
                         "amount_cents": str(paid_cents), "method": "card",
                         "received_on": "2026-07-10", "status": "received",
                         "owner_id": "dan"}, base_dir=data_dir)
    return data_dir


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: stripe_checkout swallows an exception reading payments and "
    "treats it as 'nothing received', so for an invoice already paid in full "
    "it mints a Checkout Session for the whole total, inviting a double "
    "payment, see config-inventory/hooks-actions.md"))
def test_unreadable_payments_do_not_become_an_open_balance(tmp_path, monkeypatch):
    stripe_shop(tmp_path, monkeypatch, paid_cents=250000)   # paid in full
    ok, _ = stripe_checkout_call(monkeypatch)
    assert ok["status"] == 409, "precondition: readable payments -> refused"

    real = break_reads(monkeypatch, "payments")
    result, calls = stripe_checkout_call(monkeypatch)
    monkeypatch.setattr(object_records, "read_collection_records", real)
    assert result["status"] in (409, 502, 503) and calls == [], (
        f"paid-in-full invoice, payments unreadable: status={result['status']} "
        f"amount_cents={result.get('amount_cents')} stripe calls={len(calls)}")


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: stripe_checkout passes no idempotency key, so object_stripe "
    "stamps a fresh random uuid on every call and two clicks mint two "
    "Checkout Sessions for one invoice instead of one, see "
    "config-inventory/hooks-actions.md"))
def test_two_clicks_on_pay_use_the_same_idempotency_key(tmp_path, monkeypatch):
    stripe_shop(tmp_path, monkeypatch)
    first, calls1 = stripe_checkout_call(monkeypatch)
    second, calls2 = stripe_checkout_call(monkeypatch)
    assert first["status"] == second["status"] == 200
    key1 = calls1[0]["headers"].get("Idempotency-Key")
    key2 = calls2[0]["headers"].get("Idempotency-Key")
    assert key1 and key1 == key2, (
        f"key sent on click 1: {key1!r}, on click 2: {key2!r}")


# =============================================================================
# 12. generate_tm_invoice
# =============================================================================

import test_tm_billing as ttm   # noqa: E402


def billable_hour(data_dir, log_id="t1", project="proj-acme"):
    ttm.log_time(data_dir, log_id, status="submitted", project_id=project)
    assert ttm.approve(data_dir, log_id)["ok"]


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: generate_tm_invoice numbers invoices TM-{project[:8]}-{through}, "
    "so two runs for one project and cut-off date (or two projects sharing an "
    "8-character prefix) produce distinct invoices with the SAME number, see "
    "config-inventory/hooks-actions.md"))
def test_two_tm_invoices_never_share_a_number(tmp_path, monkeypatch):
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    billable_hour(data_dir, "t1")
    ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    billable_hour(data_dir, "t2")           # approved after the first run
    second = ttm.generate({"project_id": "proj-acme", "through_date": "2026-06-30"})
    assert second["invoiced"] == 1

    numbers = [i["number"] for i in ttm.invoices(data_dir)]
    assert len(numbers) == 2 and len(set(numbers)) == 2, numbers


@pytest.mark.xfail(strict=True, reason=(
    "FINDING: generate_tm_invoice selects approved entries, creates the "
    "invoice, and only then stamps the entries billed, with no expected_rev; "
    "a second run that starts in that window bills the same hours on a second "
    "invoice, see config-inventory/hooks-actions.md"))
def test_two_overlapping_runs_do_not_bill_the_same_hours_twice(
        tmp_path, monkeypatch):
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    ttm.rate_card(data_dir, "house", 15000)
    billable_hour(data_dir, "t1")           # 1 hour at 150.00

    inner = interleave_once(
        monkeypatch, "invoices", "create_collection_record",
        lambda: ttm.generate({"project_id": "proj-acme"}))
    first = ttm.generate({"project_id": "proj-acme"})

    assert first["invoiced"] == 1 and inner and inner[0]["invoiced"] == 1, (
        "precondition: both runs saw the hour as unbilled")
    billed = sum(int(i["total_cents"]) for i in ttm.invoices(data_dir))
    assert billed == 15000, (
        f"1 approved hour (15000) appears on {len(ttm.invoices(data_dir))} "
        f"invoices totalling {billed}")


# =============================================================================
# 13. export_subject_data completeness
# =============================================================================

@pytest.mark.xfail(strict=True, reason=(
    "FINDING: export_subject_data folds only five email-keyed collections; "
    "backorders, promotion_redemptions, return_authorizations and "
    "subscriptions (all keyed by customer_email) are neither returned nor "
    "listed in not_searchable, see config-inventory/hooks-actions.md"))
def test_the_export_includes_or_admits_every_collection_keyed_by_the_email(
        tmp_path, monkeypatch):
    """Four more collections on this box hold the subject's email in
    customer_email (backorders, promotion_redemptions, return_authorizations,
    subscriptions). An export that neither returns them nor names them in
    `not_searchable` reads as 'we hold nothing else'. Either is acceptable;
    silence is not."""
    import test_privacy as tp
    from conftest import schema_header
    data_dir = tmp_path / "data"
    for package_id, collection in (("app-orders", "orders"),
                                   ("app-invoices", "invoices"),
                                   ("app-payments", "payments"),
                                   ("app-shipping", "shipments"),
                                   ("app-shop", "carts"),
                                   ("app-disputes", "disputes"),
                                   ("app-contacts", "contacts"),
                                   ("app-analytics", "conversions")):
        stage_collection(data_dir, package_id, collection)
    held = []
    extra = (("app-catalog", "backorders", {"id": "bo1", "product_id": "p1",
                                            "kind": "backorder"}),
             ("app-promotions", "promotion_redemptions",
              {"id": "pr1", "promotion_id": "promo1"}),
             ("app-returns", "return_authorizations",
              {"id": "rma1", "order_id": "o1", "reason": "damaged",
               "status": "requested"}),
             ("app-billing", "subscriptions", {"id": "sub1", "plan_id": "plan1"}))
    for package_id, collection, fields in extra:
        # Staged straight into the TSV (the way tests/test_books_spine.py
        # seeds rows): the point is what the export does with rows that
        # exist, not relation validation on their creation.
        values = {**fields, "customer_email": tp.ANNA}
        header = schema_header(package_id, collection).strip("\n").split("\t")
        stage_collection(data_dir, package_id, collection,
                         rows="\t".join(values.get(f, "") for f in header) + "\n")
        held.append(collection)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    assert [r["customer_email"] for r in rows(data_dir, "backorders")] == [tp.ANNA], (
        "precondition: the subject's row is on disk")

    result = tp.export({**tp.ADMIN, "email": tp.ANNA})
    assert result["ok"] is True
    returned = set(result["collections"])
    declared = {entry["collection"] for entry in result["not_searchable"]}
    silent = [c for c in held if c not in returned and c not in declared
              and c not in result["unavailable"]]
    assert silent == [], (
        f"rows keyed by {tp.ANNA} in {silent} are neither exported nor "
        f"declared not_searchable (exported: {sorted(returned)}, declared: "
        f"{sorted(declared)})")
