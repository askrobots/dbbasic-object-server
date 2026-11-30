"""Decision 6 (owner, 2026-11-30): scrap proceeds and vendor rebates are
contra-COGS; a barter is a sale and a purchase at fair value, taxable, via a
clearing account. Driven over HTTP with permission enforcement on, the way
a bookkeeper reaches the box.
"""

import pytest

import object_records
from scripts.try_package import Sandbox

ACCOUNTS = (("cash", "asset"), ("revenue", "income"), ("tax", "liability"),
            ("clearing", "asset"), ("printing", "expense"), ("cogs", "expense"),
            ("scrap", "expense"), ("rebates", "expense"))


@pytest.fixture()
def books():
    with Sandbox(["app-finance", "app-settings"]) as box:
        box.add_user("bea", roles=["finance"])
        box.add_user("mo", roles=["manager"])
        for account_id, kind in ACCOUNTS:
            object_records.create_collection_record(
                "fin_accounts", {"id": account_id, "name": account_id, "code": account_id,
                                 "account_type": kind, "owner_id": "bea"},
                base_dir=box.data_dir)
        for key, value in (("payments.journal.cash_account", "cash"),
                           ("payments.journal.revenue_account", "revenue"),
                           ("payments.journal.tax_account", "tax"),
                           ("barter.journal.clearing_account", "clearing"),
                           ("inventory.journal.scrap_sales_account", "scrap"),
                           ("inventory.journal.vendor_rebates_account", "rebates")):
            object_records.create_collection_record(
                "app_settings", {"key": key, "value": value}, base_dir=box.data_dir)
        yield box


def _balances(box):
    out = {}
    for line in object_records.read_collection_records("fin_journal_lines", base_dir=box.data_dir):
        net = int(line["credit_cents"] or 0) - int(line["debit_cents"] or 0)
        out[line["account_id"]] = out.get(line["account_id"], 0) + net
    return {k: v for k, v in out.items() if v}


BARTER = {"reference": "BARTER-1", "date": "2026-11-30", "counterparty": "Joe's Print",
          "given": "Catering for 20", "given_value_cents": "40000", "tax_rate_bps": "825",
          "received": "500 menus", "received_value_cents": "40000",
          "received_account": "printing"}


def test_a_barter_is_booked_as_a_taxed_sale_and_a_purchase_through_clearing(books):
    """Catering for printing, no money changing hands. Booking nothing (or
    netting the two) hides 400.00 of revenue, 400.00 of cost and the 33.00
    of sales tax owed on the sale. What is left in clearing is what the
    two sides still owe each other: here the tax, which is paid in cash."""
    status, body = books.call("bea", "POST", "/objects/action_record_barter", BARTER)
    assert status == 200, body
    assert (body["tax_cents"], body["clearing_left_cents"]) == (3300, 3300)
    assert _balances(books) == {"revenue": 40000, "tax": 3300, "printing": -40000,
                                "clearing": -3300}
    status, again = books.call("bea", "POST", "/objects/action_record_barter", BARTER)
    assert status == 200, again
    assert _balances(books)["revenue"] == 40000          # booked once by reference


def test_only_the_books_keepers_record_a_barter(books):
    status, body = books.call("mo", "POST", "/objects/action_record_barter", BARTER)
    assert status == 403, body
    assert object_records.read_collection_records("fin_journals", base_dir=books.data_dir) == []


@pytest.mark.parametrize("kind,account", [("scrap", "scrap"), ("rebate", "rebates")])
def test_scrap_and_rebates_reduce_cost_of_goods_not_income(books, kind, account):
    status, body = books.call("bea", "POST", "/objects/action_record_contra_cogs",
                              {"kind": kind, "reference": "R-1", "date": "2026-11-30",
                               "amount_cents": "1800", "description": "fryer oil"})
    assert status == 200, body
    assert _balances(books) == {"cash": -1800, account: 1800}
    accounts = {row["id"]: row for row in object_records.read_collection_records(
        "fin_accounts", base_dir=books.data_dir)}
    assert accounts[account]["account_type"] == "expense"     # contra-COGS, not income


def test_an_unmapped_contra_account_books_nothing_and_names_the_setting(books):
    row = next(r for r in object_records.read_collection_records("app_settings", base_dir=books.data_dir)
               if r["key"] == "inventory.journal.scrap_sales_account")
    object_records.delete_collection_record("app_settings", row["id"], base_dir=books.data_dir)
    status, body = books.call("bea", "POST", "/objects/action_record_contra_cogs",
                              {"kind": "scrap", "reference": "R-2", "date": "2026-11-30",
                               "amount_cents": "100"})
    assert status == 409 and body["needs_settings"] == ["inventory.journal.scrap_sales_account"]
