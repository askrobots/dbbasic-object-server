"""Decision 2 (owner, 2026-11-30): the tax rate is stamped per line at issue;
tax is computed once per rate group, half-up, the odd cent to the line with
the largest remainder; it is never recalculated after issue; and it posts
to Sales Tax Payable, not to revenue.

The checkout and fold halves are driven end to end in
tests/test_findings_handlers.py (M1, M2, M18, D2); the counter's void and
credit notes in tests/test_corner_cup_*.py. This file holds the arithmetic and
the books.
"""

import pytest

import object_lines
from test_findings_handlers import env  # noqa: F401 -- the isolated install fixture


def _line(price, rate, quantity="1"):
    return {"quantity": quantity, "unit_price_cents": str(price), "tax_rate_bps": str(rate)}


def test_four_fifty_cent_lines_at_five_percent_owe_ten_cents_not_twelve():
    """The reason tax is rounded per rate group, not per line."""
    lines = [_line(50, 500)] * 4
    assert sum(object_lines.allocate_tax(lines)) == 10
    assert object_lines.allocate_tax(lines) == [3, 3, 2, 2]
    assert object_lines.totals(lines)["tax_cents"] == 10


def test_the_odd_cent_goes_to_the_line_with_the_largest_remainder():
    # 115.5 and 53.625: the sale's 169.125 is 169; floors make 168 and the
    # cent goes to the .625.
    assert object_lines.allocate_tax([_line(1400, 825), _line(650, 825)]) == [115, 54]
    # Ties go to the earlier line.
    assert object_lines.allocate_tax([_line(10, 500), _line(10, 500), _line(10, 500)]) == [1, 1, 0]


def test_each_rate_group_is_rounded_once_on_its_own():
    lines = [_line(50, 500), _line(50, 500), _line(999, 2000), _line(700, 0)]
    shares = object_lines.allocate_tax(lines)
    assert shares[:2] == [3, 2]          # 5.0 for the 5% group
    assert shares[2] == 200              # 199.8 for the 20% group
    assert shares[3] == 0
    assert object_lines.totals(lines)["tax_cents"] == 205


def test_a_discount_line_takes_a_negative_share_of_its_rate_group():
    assert object_lines.allocate_tax([_line(1400, 825), _line(-280, 825)]) == [115, -23]


# --- tax posts to Sales Tax Payable ----------------------------------------------


def _books(env, basis):
    env.install("app-settings", "app-finance", "app-invoices", "app-payments")
    for account_id, kind in (("acct-cash", "asset"), ("acct-ar", "asset"),
                             ("acct-rev", "income"), ("acct-tax", "liability")):
        env.create("fin_accounts", {"id": account_id, "name": account_id, "code": account_id,
                                    "account_type": kind, "owner_id": "dan"})
    for key, value in (("payments.accounting_basis", basis),
                       ("payments.journal.cash_account", "acct-cash"),
                       ("payments.journal.receivable_account", "acct-ar"),
                       ("payments.journal.revenue_account", "acct-rev")):
        env.setting(key, value)
    env.enable_handlers()


def _balances(env):
    out = {}
    for line in env.rows("fin_journal_lines"):
        net = int(line["credit_cents"] or 0) - int(line["debit_cents"] or 0)
        out[line["account_id"]] = out.get(line["account_id"], 0) + net
    return {k: v for k, v in out.items() if v}


def _taxed_invoice(env, status="sent"):
    status_code, body = env.http("POST", "/collections/invoices/records", {
        "id": "inv1", "number": "INV-1", "customer_name": "Ada", "status": status,
        "issue_date": "2026-11-01", "due_date": "2026-12-31",
        "subtotal_cents": "1000", "tax_cents": "100", "total_cents": "1100",
        "owner_id": "dan"})
    assert status_code == 201, body


def _pay(env, payment_id, amount):
    status, body = env.http("POST", "/collections/payments/records", {
        "id": payment_id, "invoice_id": "inv1", "amount_cents": str(amount),
        "method": "card", "received_on": "2026-11-02", "owner_id": "dan"})
    assert status == 201, body


def test_cash_basis_books_each_receipts_share_of_tax_to_sales_tax_payable(env):
    """A payment of 1100 on a 1000 + 100 tax invoice used to credit revenue
    1100: the shop's income overstated by the tax it owes the state."""
    _books(env, "cash")
    env.setting("payments.journal.tax_account", "acct-tax")
    _taxed_invoice(env)
    _pay(env, "p1", 550)
    assert _balances(env) == {"acct-cash": -550, "acct-rev": 500, "acct-tax": 50}
    _pay(env, "p2", 550)
    assert _balances(env) == {"acct-cash": -1100, "acct-rev": 1000, "acct-tax": 100}


def test_accrual_books_the_tax_at_issue(env):
    _books(env, "accrual")
    env.setting("payments.journal.tax_account", "acct-tax")
    _taxed_invoice(env)
    assert _balances(env) == {"acct-ar": -1100, "acct-rev": 1000, "acct-tax": 100}


def test_a_taxed_sale_with_no_tax_account_is_not_booked_as_revenue(env):
    """Fail closed: with no Sales Tax Payable account mapped, booking the
    tax as revenue would be wrong in a way nobody notices; the entry is not
    composed and the answer names the setting."""
    _books(env, "cash")
    _taxed_invoice(env)
    _pay(env, "p1", 1100)
    assert env.rows("fin_journals") == []
    result = env.run("system_books", "EVENT", event="payments.record.created",
                     collection="payments", record_id="p1", action="create")
    assert result["ok"] is False
    assert result["needs_settings"] == ["payments.journal.tax_account"]


def _credit_note(env, amount=550, tax=50):
    status, body = env.http("POST", "/collections/invoices/records", {
        "id": "cn1", "doc_type": "credit_note", "number": "CN-1", "customer_name": "Ada",
        "status": "sent", "issue_date": "2026-11-05", "credits_invoice_id": "inv1",
        "subtotal_cents": str(amount - tax), "tax_cents": str(tax),
        "total_cents": str(amount), "owner_id": "dan"})
    assert status == 201, body


def test_an_accrual_credit_note_reverses_revenue_and_tax_at_its_own_rate(env):
    """Credit notes were never journaled: on accrual the credited sale
    stayed in revenue, its tax stayed owed to the state and the customer's
    balance stayed receivable. The credit note reverses all three by what
    it states (the original rate, never recalculated), and the refund that
    pays it out moves receivable to cash."""
    _books(env, "accrual")
    env.setting("payments.journal.tax_account", "acct-tax")
    _taxed_invoice(env)
    _pay(env, "p1", 1100)
    _credit_note(env)
    assert _balances(env) == {"acct-cash": -1100, "acct-ar": 550, "acct-rev": 500,
                              "acct-tax": 50}
    status, body = env.http("POST", "/collections/refunds/records", {
        "payment_id": "p1", "amount_cents": "550", "refunded_on": "2026-11-05",
        "credit_note_id": "cn1", "owner_id": "dan"})
    assert status == 201, body
    assert _balances(env) == {"acct-cash": -550, "acct-rev": 500, "acct-tax": 50}


def test_a_cash_basis_refund_of_a_credit_note_takes_back_its_own_tax(env):
    _books(env, "cash")
    env.setting("payments.journal.tax_account", "acct-tax")
    _taxed_invoice(env)
    _pay(env, "p1", 1100)
    _credit_note(env, amount=330, tax=30)
    assert _balances(env) == {"acct-cash": -1100, "acct-rev": 1000, "acct-tax": 100}
    status, body = env.http("POST", "/collections/refunds/records", {
        "payment_id": "p1", "amount_cents": "330", "refunded_on": "2026-11-05",
        "credit_note_id": "cn1", "owner_id": "dan"})
    assert status == 201, body
    assert _balances(env) == {"acct-cash": -770, "acct-rev": 700, "acct-tax": 70}


@pytest.mark.parametrize("amount,share",[(1100, 100), (550, 50), (1, 0), (11, 1)])
def test_a_receipts_tax_share_is_pro_rata_half_up(amount, share):
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parents[1] / "packages/app-payments/objects/system/books.py"
    spec = importlib.util.spec_from_file_location("books_under_test", path)
    module = importlib.util.module_from_spec(spec)
    module._logger = None
    spec.loader.exec_module(module)
    assert module.tax_share(amount, {"total_cents": "1100", "tax_cents": "100"}) == share
