"""Reads in money and stock paths that turned "could not read" into "empty".

Each of these handlers or actions caught any error around a collection read
and carried on as if the collection held nothing, or was not installed.
Not installed is a fact and still reads as empty; installed but unreadable
is an unknown, and now refuses (an action: 503, nothing written) or says
what it did not do (a reaction, which cannot refuse a write that has
already happened).
"""

import pathlib
import sys

from conftest import stage_collection

import object_records
import test_bank_reconciliation as tbr
import test_disputes as td
import test_findings_money_gates as tmg
import test_tm_billing as ttm
from test_findings_money_gates import failing_reads

PACKAGES = pathlib.Path(__file__).resolve().parents[1] / "packages"


# --- bank matcher: one payment, one bank line ----------------------------------

def test_a_payment_another_line_holds_is_not_auto_matched_again(tmp_path, monkeypatch):
    """_already_matched read bank_lines a second time and folded a failure
    to "nothing is claimed", so a payment already matched to one bank line
    could be auto-matched to a second. It now uses the lines it read."""
    data_dir = tbr.setup_env(tmp_path, monkeypatch)
    tbr.make_invoice(data_dir)
    tbr.make_payment(data_dir, "p1", cents=150000, reference="INV-1001")
    tbr.make_line(data_dir, "L0", amount=150000, desc="PAYMENT INV-1001",
                  match_status="matched", matched_to="payments/p1")
    tbr.make_line(data_dir, "L1", amount=150000, desc="PAYMENT INV-1001")

    real = object_records.read_collection_records
    calls = []

    def second_read_fails(collection, *args, **kwargs):
        if collection == "bank_lines" and sys._getframe(1).f_code.co_filename.endswith(
                "bank_matcher.py"):
            calls.append(collection)
            if len(calls) > 1:
                raise OSError("simulated: bank_lines unreadable")
        return real(collection, *args, **kwargs)

    monkeypatch.setattr(object_records, "read_collection_records", second_read_fails)
    result = tbr.run_object("system_bank_matcher", {})
    monkeypatch.setattr(object_records, "read_collection_records", real)

    assert result["auto_matched"] == 0, result
    assert tbr.line(data_dir, "L1")["matched_to"] == ""


# --- gift cards: issued when the money is here ---------------------------------

def gift_card_sale(tmp_path, monkeypatch):
    data = tmg.wallet_env(tmp_path, monkeypatch)

    def make(collection, record):
        return object_records.create_collection_record(collection, record, base_dir=data)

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
    return data, event


def gift_cards(data):
    return [w for w in object_records.read_collection_records("wallets", base_dir=data)
            if w.get("kind") == "gift_card"]


def test_unreadable_refunds_open_no_gift_card(tmp_path, monkeypatch):
    """Refunds that could not be read counted as none, so a card was opened
    for money that may already have gone back. Unknown is not settled; the
    next payment event opens it once refunds read again."""
    data, event = gift_card_sale(tmp_path, monkeypatch)
    with failing_reads("refunds", "gift_card_issue.py") as fired:
        result = tmg.run_object("system_gift_card_issue", dict(event), "app-billing",
                                method="EVENT").result
    assert fired
    assert "refunds unreadable" in result["skipped"], result
    assert gift_cards(data) == []

    again = tmg.run_object("system_gift_card_issue", dict(event), "app-billing",
                           method="EVENT").result
    assert again.get("issued") == 1, again
    assert len(gift_cards(data)) == 1


# --- the books: a movement booked once, on create ------------------------------

def books_env(tmp_path, monkeypatch, *, ledger):
    data = tmp_path / "data"
    for package, name in (("app-finance", "fin_journals"),
                          ("app-finance", "fin_journal_lines"),
                          ("app-finance", "fin_accounts"),
                          ("app-settings", "app_settings"), *ledger):
        stage_collection(data, package, name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    return data


def test_unreadable_books_are_not_books_that_are_not_installed_for_stock(
        tmp_path, monkeypatch):
    """system_stock_books read an unreadable fin_journals as "books not
    installed" and skipped; it fires once, on create, so the loss was never
    booked and nothing said so."""
    data = books_env(tmp_path, monkeypatch, ledger=(
        ("app-catalog", "products"), ("app-catalog", "locations"),
        ("app-catalog", "stock_moves")))
    object_records.create_collection_record(
        "products", {"id": "p1", "name": "Mug", "owner_id": "shop"}, base_dir=data)
    object_records.create_collection_record(
        "locations", {"id": "shelf", "name": "Shelf", "location_type": "warehouse",
                      "owner_id": "shop"}, base_dir=data)
    object_records.create_collection_record(
        "stock_moves", {"id": "m1", "product_id": "p1", "from_location_id": "shelf",
                        "quantity": "1", "unit_cost_cents": "500", "reason": "breakage",
                        "occurred_at": "2026-07-01", "owner_id": "shop"}, base_dir=data)
    event = {"event": "stock_moves.record.created", "collection": "stock_moves",
             "record_id": "m1", "action": "create"}
    with failing_reads("fin_journals", "stock_books.py") as fired:
        result = tmg.run_object("system_stock_books", dict(event), "app-catalog",
                                method="EVENT").result
    assert fired
    assert result["ok"] is False and result["books_unreadable"], result
    assert "stock_moves/m1" in result["error"]
    assert "not installed" not in result["skipped"]


def test_unreadable_books_are_not_books_that_are_not_installed_for_wallets(
        tmp_path, monkeypatch):
    data = books_env(tmp_path, monkeypatch, ledger=(
        ("app-billing", "wallets"), ("app-billing", "wallet_entries")))
    object_records.create_collection_record(
        "wallets", {"id": "w1", "owner_id": "ada", "is_active": "true"}, base_dir=data)
    object_records.create_collection_record(
        "wallet_entries", {"id": "e1", "wallet_id": "w1", "amount_minor": "500",
                           "kind": "topup", "owner_id": "ada"}, base_dir=data)
    event = {"event": "wallet_entries.record.created", "collection": "wallet_entries",
             "record_id": "e1", "action": "create"}
    with failing_reads("fin_journal_lines", "wallet_books.py") as fired:
        result = tmg.run_object("system_wallet_books", dict(event), "app-billing",
                                method="EVENT").result
    assert fired
    assert result["ok"] is False and result["books_unreadable"], result
    assert "wallet_entries/e1" in result["error"]


def test_books_that_are_not_installed_still_skip_quietly(tmp_path, monkeypatch):
    data = tmp_path / "data"
    stage_collection(data, "app-billing", "wallet_entries")
    stage_collection(data, "app-settings", "app_settings")
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data))
    event = {"event": "wallet_entries.record.created", "collection": "wallet_entries",
             "record_id": "e1", "action": "create"}
    result = tmg.run_object("system_wallet_books", dict(event), "app-billing",
                            method="EVENT").result
    assert result == {"ok": True, "skipped": "books not installed (fin_journals absent)"}


# --- disputes: compensated once ------------------------------------------------

def test_an_unreadable_order_history_sends_no_second_replacement(tmp_path, monkeypatch):
    """_already_replaced read unreadable orders as "not replaced yet", and
    _copy_lines read unreadable order lines as none, so a retry could send
    a second replacement, or a first one with no goods on it. Now 503,
    nothing written, the claim released, and the retry replaces once."""
    data_dir, objects_root = td.shop_with_a_dispute(tmp_path, monkeypatch)
    for unreadable in ("orders", "order_lines"):
        with failing_reads(unreadable, "resolve_dispute.py") as fired:
            refused = td.resolve(objects_root, dispute_id="dis-1",
                                 resolution_kind="replacement", today="2026-07-20")
        assert fired, unreadable
        assert refused.get("status") == 503, (unreadable, refused)
        assert len(td.orders(data_dir)) == 1, unreadable      # the original only

    done = td.resolve(objects_root, dispute_id="dis-1",
                      resolution_kind="replacement", today="2026-07-20")
    assert done["ok"] is True
    lines = [row for row in object_records.read_collection_records(
        "order_lines", base_dir=data_dir) if row["order_id"] == done["order_id"]]
    assert len(lines) == 1 and len(td.orders(data_dir)) == 2


# --- time and materials: an invoice with everything owed on it -----------------

def test_unreadable_expenses_raise_no_invoice(tmp_path, monkeypatch):
    """Expenses that could not be read were "no expenses": the invoice went
    out with the hours alone. Now 503 and no invoice."""
    data_dir = ttm.setup_env(tmp_path, monkeypatch)
    stage_collection(data_dir, "app-finance", "expenses")
    ttm.rate_card(data_dir, "house", 15000)
    ttm.log_time(data_dir, "t1", status="submitted", seconds=ttm.HOUR)
    ttm.approve(data_dir, "t1")

    for unreadable in ("expenses", "time_logs"):
        with failing_reads(unreadable, "generate_tm_invoice.py") as fired:
            refused = ttm.generate({"project_id": "proj-acme"})
        assert fired, unreadable
        assert refused.get("status") == 503, (unreadable, refused)
        assert ttm.invoices(data_dir) == []

    assert ttm.generate({"project_id": "proj-acme"})["invoiced"] == 1
