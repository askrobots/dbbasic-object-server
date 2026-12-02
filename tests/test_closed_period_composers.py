"""A closed period stays closed for EVERY writer of journals, the composers
included -- and a fact that arrives late lands in the next open period,
flagged, rather than in the closed one or nowhere.

Reported by a simulated-company trial (bug report 2026-11-30-01-58-25-CST):
November was closed (a fin_closed_periods row for 2026-11-01..30), and
HTTP journal writes into November were refused. Then an expense incurred
on 2026-11-15 was approved, and a payment received on 2026-11-29 was
recorded, and each posted a journal dated inside November. The period
lock lived in hook_fin_journals, which only the HTTP write path calls;
every composer writes at the storage level, so the filed month changed
and nothing told the operator.

Two halves of the fix, both pinned here:

1. The rule is a locked check on fin_journals and fin_journal_lines
   (`locked_checks.closed_period`), so object_records refuses a journal
   or line write into a closed period whoever makes it.
2. A composer whose natural date is closed books on the first open day
   after the period (object_finance.compose_posted_journal), keeps the
   real date in occurred_on, names the period in the description, and
   sets period_review=pending, which the attention board counts.

Every composer is driven through its real object: system_books
(payments, refunds, bounces, invoice issue), system_expense_books
(approval and the reversal on rejection), system_fin_recurring_runner,
system_stock_books, action_apply_count, action_resolve_bank_line (fee,
interest, transfer, NSF), action_record_count, system_wallet_books; plus
action_reverse_journal (which refuses and asks for a date) and
object_materialize (generic, so it is refused and reports the period).
"""

import json
import pathlib
import threading
from datetime import date, datetime, timedelta, timezone

import pytest

from conftest import stage_collection

import object_execution
import object_finance
import object_materialize
import object_records
import python_object_runtime

import test_bank_reconciliation as bank
import test_books_spine as spine
import test_cash_counts as cash_counts
import test_cogs_on_sale as cogs
import test_expenses as expenses
import test_inventory_adjustments as stock
import test_wallet_books as wallets
from test_attention_declared import ADMIN, shipped_count
from test_object_server import TEST_ADMIN_TOKEN, enable_admin_token, request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
FINANCE = REPO_ROOT / "packages" / "app-finance"
RUNTIME = python_object_runtime.PythonObjectRuntime()

NOV_START, NOV_END, DEC_1 = "2026-11-01", "2026-11-30", "2026-12-01"


def close(data_dir, *, start=NOV_START, end=NOV_END, owner="", pid="cp-nov",
          reason="November filed"):
    """Close a period. fin_closed_periods is staged on first use."""
    if not (data_dir / "schemas" / "fin_closed_periods.json").exists():
        stage_collection(data_dir, "app-finance", "fin_closed_periods")
    return object_records.create_collection_record(
        "fin_closed_periods",
        {"id": pid, "start_date": start, "end_date": end, "reason": reason,
         "owner_id": owner}, base_dir=data_dir)


def all_journals(data_dir):
    return object_records.read_collection_records("fin_journals", base_dir=data_dir)


def assert_nothing_in(data_dir, start=NOV_START, end=NOV_END):
    """The invariant every test ends on: no journal written after the close
    is dated inside the closed period."""
    inside = [j for j in all_journals(data_dir) if start <= j["date"][:10] <= end]
    assert inside == [], inside


def assert_redated(journal, *, occurred, booked=DEC_1):
    assert journal["date"] == booked
    assert journal["occurred_on"] == occurred
    assert journal["period_review"] == "pending"
    assert f"[{occurred} fell in closed period" in journal["description"]
    assert journal["status"] == "posted"


def by_marker(data_dir, marker):
    [journal] = [j for j in all_journals(data_dir) if j["generated_from"] == marker]
    return journal


# --- the reported cases --------------------------------------------------------


def test_a_payment_received_in_a_closed_month_books_on_the_first_open_day(
        tmp_path, monkeypatch):
    """The report's payment: received 2026-11-29, recorded after November
    was closed. It used to post dated 2026-11-29, into the filed month."""
    data_dir = spine.setup_env(tmp_path, monkeypatch, basis="cash")
    close(data_dir, owner="dan")
    object_records.create_collection_record(
        "payments", {"id": "p1", "invoice_id": "inv1", "amount_cents": "4000",
                     "method": "card", "received_on": "2026-11-29", "reference": "late",
                     "status": "received", "owner_id": "dan"}, base_dir=data_dir)

    result = spine.fire("payments", "p1", "created").result
    assert result["ok"] and result["posted"] is True, result
    assert result["redated"]["occurred_on"] == "2026-11-29"
    assert result["redated"]["date"] == DEC_1
    assert result["redated"]["closed_periods"][0]["id"] == "cp-nov"

    journal = by_marker(data_dir, "payments/p1")
    assert_redated(journal, occurred="2026-11-29")
    lines = {l["account_id"]: l for l in spine.lines_for(data_dir, journal["id"])}
    assert lines[spine.CASH]["debit_cents"] == "4000"        # the money is whole
    assert lines[spine.REV]["credit_cents"] == "4000"

    # A replayed event finds the journal it booked; nothing twice.
    again = spine.fire("payments", "p1", "created").result
    assert again["skipped"].startswith("already composed")
    assert len(all_journals(data_dir)) == 1
    assert_nothing_in(data_dir)


def test_an_expense_incurred_in_a_closed_month_and_approved_later_books_after_it(
        tmp_path, monkeypatch):
    """The report's expense: incurred 2026-11-15, approved after the close."""
    data_dir = expenses.setup_env(tmp_path, monkeypatch)
    close(data_dir, owner="dana")
    expenses.spend(data_dir, "e1", incurred_on="2026-11-15", status="submitted")
    object_records.update_collection_record("expenses", "e1", {"status": "approved"},
                                            base_dir=data_dir)

    result = expenses.post_books(data_dir, "e1")
    assert result["ok"] and result["posted"] is True, result
    assert_redated(by_marker(data_dir, "expenses/e1"), occurred="2026-11-15")
    assert_nothing_in(data_dir)


def test_rejecting_an_expense_booked_before_the_close_reverses_it_after(
        tmp_path, monkeypatch):
    """The booking is in November and stays there (it was right when it was
    made); the reversal is the late fact and goes to December."""
    data_dir = expenses.setup_env(tmp_path, monkeypatch)
    expenses.spend(data_dir, "e1", incurred_on="2026-11-15", status="submitted")
    object_records.update_collection_record("expenses", "e1", {"status": "approved"},
                                            base_dir=data_dir)
    booked = expenses.post_books(data_dir, "e1")
    assert booked["posted"] is True
    original = by_marker(data_dir, "expenses/e1")
    assert original["date"] == "2026-11-15"

    close(data_dir, owner="dana")
    object_records.update_collection_record("expenses", "e1", {"status": "rejected"},
                                            base_dir=data_dir)
    result = expenses.post_books(data_dir, "e1")
    assert result["reversed"], result
    reversal = by_marker(data_dir, f"reversal:{original['id']}")
    assert_redated(reversal, occurred="2026-11-15")
    assert object_records.get_collection_record(
        "fin_journals", original["id"], base_dir=data_dir)["date"] == "2026-11-15"


# --- every other composer ------------------------------------------------------


def test_a_refund_a_bounce_and_an_invoice_issue_in_a_closed_month_book_after_it(
        tmp_path, monkeypatch):
    """system_books' other three entries (accrual basis, so the issue entry
    exists). The invoice was issued, paid and refunded in November, all
    recorded after the close."""
    data_dir = spine.setup_env(tmp_path, monkeypatch, basis="accrual")
    close(data_dir, owner="dan")
    object_records.update_collection_record(
        "invoices", "inv1", {"status": "sent", "issue_date": "2026-11-03"}, base_dir=data_dir)
    assert spine.fire("invoices", "inv1", "updated").result["posted"] is True
    object_records.create_collection_record(
        "payments", {"id": "p1", "invoice_id": "inv1", "amount_cents": "10000",
                     "method": "card", "received_on": "2026-11-10", "status": "received",
                     "owner_id": "dan"}, base_dir=data_dir)
    spine.fire("payments", "p1", "created")
    object_records.create_collection_record(
        "refunds", {"id": "r1", "payment_id": "p1", "invoice_id": "inv1",
                    "amount_cents": "2500", "refunded_on": "2026-11-12", "owner_id": "dan"},
        base_dir=data_dir)
    assert spine.fire("refunds", "r1", "created").result["posted"] is True
    object_records.update_collection_record("payments", "p1", {"status": "bounced"},
                                            base_dir=data_dir)
    assert spine.fire("payments", "p1", "updated").result["posted"] is True

    assert_redated(by_marker(data_dir, "invoices/inv1:issued"), occurred="2026-11-03")
    assert_redated(by_marker(data_dir, "payments/p1"), occurred="2026-11-10")
    assert_redated(by_marker(data_dir, "refunds/r1"), occurred="2026-11-12")
    assert_redated(by_marker(data_dir, "payments/p1:bounced"), occurred="2026-11-10")
    assert_nothing_in(data_dir)


def test_a_recurring_entry_due_in_a_closed_month_books_after_it_and_the_schedule_advances(
        tmp_path, monkeypatch):
    data_dir = spine.setup_env(tmp_path, monkeypatch)
    close(data_dir, owner="dan")
    spine.add_template(data_dir, tid="t1", next_run="2026-11-15")
    spine.add_template(data_dir, tid="t2", next_run="2026-11-20", auto_post="false")

    result = spine.run_recurring({"today": "2026-12-02"}).result
    assert result["ran"] == 2, result
    assert_redated(by_marker(data_dir, "fin_recurring/t1:2026-11-15"), occurred="2026-11-15")
    draft = by_marker(data_dir, "fin_recurring/t2:2026-11-20")
    assert draft["status"] == "draft"                         # auto_post off: still a draft
    assert (draft["date"], draft["occurred_on"], draft["period_review"]) == (
        DEC_1, "2026-11-20", "pending")
    tpl = object_records.get_collection_record("fin_recurring", "t1", base_dir=data_dir)
    assert (tpl["last_run"], tpl["next_run"]) == ("2026-11-15", "2026-12-15")
    assert_nothing_in(data_dir)


def test_a_stock_loss_and_a_sale_in_a_closed_month_book_after_it(tmp_path, monkeypatch):
    data_dir = cogs.setup_env(tmp_path, monkeypatch)
    close(data_dir, owner="shop")
    object_records.create_collection_record(
        "stock_moves",
        {"id": "mv-sale", "product_id": "p1", "from_location_id": "loc-shelf",
         "to_location_id": "loc-customer", "quantity": "3", "unit_cost_cents": "250",
         "reason": "sale", "occurred_at": "2026-11-24", "owner_id": "shop"},
        base_dir=data_dir)
    object_records.create_collection_record(
        "stock_moves",
        {"id": "mv-waste", "product_id": "p1", "from_location_id": "loc-shelf",
         "to_location_id": "", "quantity": "1", "unit_cost_cents": "250",
         "reason": "waste", "occurred_at": "2026-11-25T09:30:00Z", "owner_id": "shop"},
        base_dir=data_dir)
    assert cogs.fire_stock_books("mv-sale")["posted"] is True
    assert cogs.fire_stock_books("mv-waste")["posted"] is True
    assert_redated(by_marker(data_dir, "stock_moves/mv-sale"), occurred="2026-11-24")
    assert_redated(by_marker(data_dir, "stock_moves/mv-waste"), occurred="2026-11-25")
    assert_nothing_in(data_dir)


def test_a_stock_count_dated_in_a_closed_month_books_its_variance_after_it(
        tmp_path, monkeypatch):
    data_dir = stock.setup_env(tmp_path, monkeypatch)
    stock.make_product(data_dir, cost="250")
    stock.make_location(data_dir)
    stock.make_move(data_dir, "mv-in", reason="purchase", qty="10", to_loc="loc1")
    close(data_dir, owner="dan")
    result = stock.apply_count({"product_id": "prod1", "location_id": "loc1",
                                "counted_qty": "7", "counted_on": "2026-11-30"})
    assert result["status"] == 200 and result["journal"]["posted"] is True, result
    journal = object_records.get_collection_record(
        "fin_journals", result["journal"]["journal_id"], base_dir=data_dir)
    assert_redated(journal, occurred="2026-11-30")
    assert_nothing_in(data_dir)


@pytest.mark.parametrize("kind", ["fee", "interest", "transfer", "nsf"])
def test_a_bank_line_resolved_after_its_month_closed_books_after_it(
        tmp_path, monkeypatch, kind):
    """The case fin_closed_periods' own description named in advance: a
    late bank-line resolution dated into a closed period."""
    data_dir = bank.setup_env(tmp_path, monkeypatch, settings=(
        ("reconcile.journal.fees_account", bank.FEES),
        ("reconcile.journal.interest_account", bank.INTEREST),
        ("payments.accounting_basis", "cash"),
        ("payments.journal.cash_account", bank.CASH),
        ("payments.journal.revenue_account", bank.REV)))
    payload = {"line_id": "L1", "kind": kind}
    amount = {"fee": -2500, "interest": 812, "transfer": -100000, "nsf": -150000}[kind]
    if kind == "transfer":
        payload["counterpart_bank_account_id"] = bank.ACCOUNT_2
    if kind == "nsf":
        bank.make_invoice(data_dir)
        bank.make_payment(data_dir, "p1", cents=150000, on="2026-11-02")
        payload["payment_id"] = "p1"
    bank.make_line(data_dir, "L1", amount=amount, on="2026-11-20", desc=kind.upper())
    close(data_dir, owner="dan")

    result = bank.run_object("action_resolve_bank_line", payload)
    assert result["status"] == 200, result
    assert result["journal"]["posted"] is True, result
    journal = object_records.get_collection_record(
        "fin_journals", result["journal"]["journal_id"], base_dir=data_dir)
    assert_redated(journal, occurred="2026-11-20")
    assert bank.line(data_dir, "L1")["match_status"] == "resolved"
    assert_nothing_in(data_dir)


def test_a_cash_count_dated_in_a_closed_month_books_its_variance_after_it(
        tmp_path, monkeypatch):
    data_dir = cash_counts.setup_env(tmp_path, monkeypatch)
    cash_counts.make_till(data_dir)
    cash_counts.book_cash(data_dir, 20000)
    close(data_dir, owner="dan")
    result = cash_counts.count({"value_account_id": cash_counts.TILL,
                                "counted_minor": 19750, "counted_on": "2026-11-30"})
    assert result["status"] == 200 and result["journal"]["posted"] is True, result
    journal = object_records.get_collection_record(
        "fin_journals", result["journal"]["journal_id"], base_dir=data_dir)
    assert_redated(journal, occurred="2026-11-30")
    assert cash_counts.counts(data_dir)[0]["journal_id"] == journal["id"]
    assert_nothing_in(data_dir)


def test_a_wallet_entry_in_a_closed_stretch_books_after_it(tmp_path, monkeypatch):
    """A wallet entry is dated when it is written (created_at), so the
    closed stretch here is the one ending today."""
    data_dir = wallets.setup_books(tmp_path, monkeypatch)
    # The server stamps created_at in UTC (object_records._apply_auto_created_at),
    # so "today" must be the UTC date too, or the test fails every evening west of
    # Greenwich, when the local date is still yesterday's.
    today = datetime.now(timezone.utc).date()
    start, end = (today - timedelta(days=3)).isoformat(), today.isoformat()
    tomorrow = (today + timedelta(days=1)).isoformat()
    close(data_dir, start=start, end=end, owner="dan")
    wallets.stage_entry(data_dir, "e1", 5000, "topup")
    result = wallets.fire("e1")
    assert result["ok"] and result["posted"] is True, result
    assert_redated(by_marker(data_dir, "wallet_entries/e1"), occurred=end, booked=tomorrow)
    assert_nothing_in(data_dir, start, end)


# --- the two that do not move the date -----------------------------------------


def test_reversing_by_hand_into_a_closed_month_is_refused_and_asks_for_a_date(
        tmp_path, monkeypatch):
    """A person is at the keyboard, so the reversal asks rather than moves
    (its docstring's rejected alternative), and an open date is honoured."""
    data_dir = spine.setup_env(tmp_path, monkeypatch)
    spine.make_posted_journal(data_dir)               # dated 2026-07-01
    close(data_dir, start="2026-07-01", end="2026-07-31", owner="dan", pid="cp-jul")
    identity = {"user_id": "dan", "roles": []}

    refused = spine.reverse({"journal_id": "j1", "_identity": identity}).result
    assert refused["status"] == 409 and "closed period" in refused["error"]
    assert len(all_journals(data_dir)) == 1

    ok = spine.reverse({"journal_id": "j1", "date": "2026-08-03", "_identity": identity}).result
    assert ok["status"] == 200 and ok["posted"] is True
    mirror = object_records.get_collection_record("fin_journals", ok["reversal_id"],
                                                  base_dir=data_dir)
    assert mirror["date"] == "2026-08-03" and mirror["period_review"] == ""


def test_a_period_closed_while_a_reversal_is_in_flight_refuses_it(tmp_path, monkeypatch):
    """The action's own check passes, then the month closes before the
    header is written: the locked check refuses the header, and compose
    (told to refuse) answers that rather than moving the date."""
    data_dir = spine.setup_env(tmp_path, monkeypatch)
    spine.make_posted_journal(data_dir)
    close_in_flight(monkeypatch, data_dir, start="2026-07-01", end="2026-07-31", owner="dan")
    result = spine.reverse({"journal_id": "j1",
                            "_identity": {"user_id": "dan", "roles": []}}).result
    assert result["status"] == 409 and "closed period" in result["error"], result
    assert [j["id"] for j in all_journals(data_dir)] == ["j1"]


def test_materialize_never_writes_into_a_closed_period_and_reports_it(tmp_path, monkeypatch):
    """object_materialize is generic (it does not know which field of an
    output is its date), so it is not re-dated: the locked check refuses
    the closed month's header, the pass reports it, and the open months
    are generated as usual.

    The shipped fin_journal_lines schema validates journal_id and
    account_id as relations, and materialize writes a journal's lines
    BEFORE its header (the header is its commit signal), so against the
    shipped schema it cannot generate a journal at all -- before this
    change as after it (fin_recurring_runner is the engine that runs).
    The staged lines schema here drops only those two relations; its
    locked check is the shipped one, and it lets the orphan lines through
    (their parent does not exist yet) for the header's check to decide."""
    data_dir = tmp_path / "data"
    for name in ("fin_journals", "fin_journal_lines", "fin_recurring"):
        stage_collection(data_dir, "app-finance", name)
    lines_schema = data_dir / "schemas" / "fin_journal_lines.json"
    relaxed = json.loads(lines_schema.read_text())
    for field in relaxed["fields"]:
        if field["name"] in ("journal_id", "account_id"):
            field["type"] = "text"
            field.pop("relation", None)
    lines_schema.write_text(json.dumps(relaxed))
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    close(data_dir, start="2026-06-01", end="2026-06-30")
    template = json.dumps([
        {"account_id": "acct_cash", "debit_cents": 1000, "credit_cents": 0},
        {"account_id": "acct_rev", "debit_cents": 0, "credit_cents": 1000}])
    object_records.create_collection_record(
        "fin_recurring", {"id": "rec1", "name": "Rent", "template_lines": template,
                          "frequency": "monthly", "next_run": "2026-05-01",
                          "auto_post": "true", "is_active": "true"}, base_dir=data_dir)
    definition = {
        "id": "matgen_rent", "name": "Rent", "source_collection": "fin_recurring",
        "source_filter": json.dumps({"is_active": "true"}),
        "trigger": json.dumps({"mode": "scheduled", "interval_seconds": 3600,
                               "period_field": "frequency", "anchor_field": "next_run"}),
        "output_collection": "fin_journals", "child_collection": "fin_journal_lines",
        "child_source_field": "template_lines", "child_link_field": "journal_id",
        "idempotency_key": "matgen_{definition_id}_{source_id}_{period_start}",
        "mapping": json.dumps({"date": {"from_period": "period_start"},
                               "description": {"template": "Rent ({period_label})"},
                               "status": {"literal": "posted"}}),
        "balance_check": json.dumps({"debit_field": "debit_cents",
                                     "credit_field": "credit_cents"}),
        "last_run_at": "", "actor": "daemon:materialize", "enabled": "true", "block": "false"}
    from datetime import datetime, timezone
    result = object_materialize.generate_definition(
        definition, base_dir=data_dir, now=datetime(2026, 8, 15, tzinfo=timezone.utc))
    assert sorted(j["date"] for j in all_journals(data_dir)) == [
        "2026-05-01", "2026-07-01", "2026-08-01"]
    [error] = result["errors"]
    assert error["period_start"] == "2026-06-01" and "are closed" in error["error"]
    assert_nothing_in(data_dir, "2026-06-01", "2026-06-30")


# --- the lock itself -------------------------------------------------------------


def books(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    for name in ("fin_journals", "fin_journal_lines", "fin_accounts", "fin_closed_periods"):
        stage_collection(data_dir, "app-finance", name)
    monkeypatch.setenv("DBBASIC_DATA_DIR", str(data_dir))
    object_records.create_collection_record(
        "fin_accounts", {"id": "cash", "name": "Cash", "account_type": "asset",
                         "owner_id": "dan"}, base_dir=data_dir)
    return data_dir


def journal_row(jid, day, **extra):
    return {"id": jid, "date": day, "description": jid, "status": "draft",
            "kind": "standard", "owner_id": "dan", **extra}


def test_no_storage_level_writer_can_create_edit_move_or_delete_in_a_closed_period(
        tmp_path, monkeypatch):
    """What every composer used to do, done directly: below the hooks."""
    data_dir = books(tmp_path, monkeypatch)
    object_records.create_collection_record("fin_journals", journal_row("j-nov", "2026-11-10"),
                                            base_dir=data_dir)
    object_records.create_collection_record("fin_journals", journal_row("j-dec", "2026-12-10"),
                                            base_dir=data_dir)
    object_records.create_collection_record(
        "fin_journal_lines", {"id": "l-nov", "journal_id": "j-nov", "account_id": "cash",
                              "debit_cents": "100", "owner_id": "dan"}, base_dir=data_dir)
    close(data_dir, owner="dan")

    def refused(call):
        with pytest.raises(object_records.CheckRefusedError) as caught:
            call()
        assert caught.value.check == "closed_period" and caught.value.status == 409
        assert "2026-11-01 to 2026-11-30" in str(caught.value)

    refused(lambda: object_records.create_collection_record(
        "fin_journals", journal_row("j-new", "2026-11-29"), base_dir=data_dir))
    refused(lambda: object_records.update_collection_record(
        "fin_journals", "j-nov", {"description": "typo"}, base_dir=data_dir))
    refused(lambda: object_records.update_collection_record(        # moved out
        "fin_journals", "j-nov", {"date": "2026-12-01"}, base_dir=data_dir))
    refused(lambda: object_records.update_collection_record(        # moved in
        "fin_journals", "j-dec", {"date": "2026-11-30"}, base_dir=data_dir))
    refused(lambda: object_records.delete_collection_record(
        "fin_journals", "j-nov", base_dir=data_dir))
    refused(lambda: object_records.create_collection_record(
        "fin_journal_lines", {"id": "l-x", "journal_id": "j-nov", "account_id": "cash",
                              "credit_cents": "100", "owner_id": "dan"}, base_dir=data_dir))
    refused(lambda: object_records.update_collection_record(
        "fin_journal_lines", "l-nov", {"debit_cents": "1"}, base_dir=data_dir))
    refused(lambda: object_records.update_collection_record(        # moved to December
        "fin_journal_lines", "l-nov", {"journal_id": "j-dec"}, base_dir=data_dir))
    refused(lambda: object_records.delete_collection_record(
        "fin_journal_lines", "l-nov", base_dir=data_dir))

    # December is open, and other books are not bound by dan's close.
    object_records.update_collection_record("fin_journals", "j-dec", {"description": "fine"},
                                            base_dir=data_dir)
    object_records.create_collection_record(
        "fin_journals", journal_row("j-pat", "2026-11-29", owner_id="pat"), base_dir=data_dir)
    # Nothing in November moved.
    nov = object_records.get_collection_record("fin_journals", "j-nov", base_dir=data_dir)
    assert (nov["date"], nov["description"]) == ("2026-11-10", "j-nov")


def test_an_unreadable_period_list_refuses_the_write_and_the_composer(tmp_path, monkeypatch):
    """Fail closed both places: the lock answers 503, and compose raises
    rather than book a date it could not check."""
    data_dir = books(tmp_path, monkeypatch)
    path = object_records.collection_records_file("fin_closed_periods", base_dir=data_dir)
    path.write_text("start_date\tend_date\n2026-11-01\t2026-11-30\n")    # no id column
    with pytest.raises(object_records.CheckRefusedError) as caught:
        object_records.create_collection_record(
            "fin_journals", journal_row("j1", "2026-12-05"), base_dir=data_dir)
    assert caught.value.status == 503
    with pytest.raises(Exception):
        object_finance.compose_posted_journal(
            data_dir, generated_from="x/1", date="2026-12-05", description="x",
            lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                             "credit_cents": 5}],
            owner_id="dan")
    assert all_journals(data_dir) == []


def test_consecutive_closed_periods_book_on_the_first_day_after_the_last(tmp_path, monkeypatch):
    data_dir = books(tmp_path, monkeypatch)
    close(data_dir, owner="dan")
    close(data_dir, start="2026-12-01", end="2026-12-31", owner="dan", pid="cp-dec")
    assert object_finance.next_open_date("2026-11-29", base_dir=data_dir, owner_id="dan")[0] \
        == "2027-01-01"
    result = object_finance.compose_posted_journal(
        data_dir, generated_from="x/1", date="2026-11-29", description="late",
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    journal = by_marker(data_dir, "x/1")
    assert_redated(journal, occurred="2026-11-29", booked="2027-01-01")
    assert [p["id"] for p in result["redated"]["closed_periods"]] == ["cp-nov", "cp-dec"]
    assert "2026-11-01 to 2026-12-31" in journal["description"]


def test_a_long_description_still_fits_with_its_note(tmp_path, monkeypatch):
    data_dir = books(tmp_path, monkeypatch)
    close(data_dir, owner="dan")
    object_finance.compose_posted_journal(
        data_dir, generated_from="x/1", date="2026-11-29", description="y" * 300,
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    journal = by_marker(data_dir, "x/1")
    assert len(journal["description"]) == 300
    assert journal["description"].endswith("fell in closed period 2026-11-01 to 2026-11-30]")


def close_in_flight(monkeypatch, data_dir, **period):
    """Close a period the moment the first fin_journals header write
    arrives at object_records -- after the composer looked and found the
    date open, before the write lock."""
    real = object_records.create_collection_record
    state = {"armed": True}

    def patched(collection, record, *args, **kwargs):
        if collection == "fin_journals" and state["armed"]:
            state["armed"] = False
            worker = threading.Thread(target=lambda: close(data_dir, **period))
            worker.start()
            worker.join(timeout=20)
        return real(collection, record, *args, **kwargs)

    monkeypatch.setattr(object_records, "create_collection_record", patched)


def test_a_period_closed_while_a_composer_is_in_flight_moves_the_entry_not_into_it(
        tmp_path, monkeypatch):
    """The composer looked, November was open; it closed before the header
    landed. The locked check refuses the header and compose looks again."""
    data_dir = books(tmp_path, monkeypatch)
    close_in_flight(monkeypatch, data_dir, owner="dan")
    result = object_finance.compose_posted_journal(
        data_dir, generated_from="x/1", date="2026-11-29", description="racing",
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    assert result["posted"] is True and result["redated"]["date"] == DEC_1
    assert_redated(by_marker(data_dir, "x/1"), occurred="2026-11-29")
    assert_nothing_in(data_dir)


# --- over HTTP, the review flag, and reopening -----------------------------------


AUTH = [("authorization", f"Token {TEST_ADMIN_TOKEN}")]


def http(path, method="GET", body=None):
    status, _, payload = request(path, method=method, headers=AUTH,
                                 body=json.dumps(body).encode() if body is not None else b"")
    return status, payload


def http_books(tmp_path, monkeypatch):
    data_dir = books(tmp_path, monkeypatch)
    monkeypatch.setenv("DBBASIC_OBJECTS_DIR", str(FINANCE / "objects"))
    enable_admin_token(monkeypatch)
    return data_dir


def test_a_direct_http_journal_write_into_a_closed_month_is_still_refused(
        tmp_path, monkeypatch):
    data_dir = http_books(tmp_path, monkeypatch)
    close(data_dir)
    status, payload = http("/collections/fin_journals/records", "POST",
                           {"date": "2026-11-29", "description": "by hand"})
    assert status == 409 and payload["code"] == "hook_rejected", payload
    assert "are closed" in payload["error"]
    status, payload = http("/collections/fin_journals/records", "POST",
                           {"date": "2026-12-02", "description": "by hand"})
    assert status in (200, 201), payload
    assert_nothing_in(data_dir)


def test_the_review_flag_is_counted_and_clears_on_a_posted_journal(tmp_path, monkeypatch):
    """The operator is told (attention), can look, and can say so -- on a
    journal that is otherwise final."""
    data_dir = http_books(tmp_path, monkeypatch)
    close(data_dir)
    result = object_finance.compose_posted_journal(
        data_dir, generated_from="payments/p9", date="2026-11-29", description="Payment",
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    journal_id = result["journal_id"]
    assert shipped_count("app-finance", "journals_after_close", data_dir, ADMIN)["count"] == 1

    status, payload = http(f"/collections/fin_journals/records/{journal_id}", "PUT",
                           {"description": "rewritten"})
    assert status == 409, payload                                   # still final
    status, payload = http(f"/collections/fin_journals/records/{journal_id}", "PUT",
                           {"period_review": "reviewed"})
    assert status == 200, payload
    assert shipped_count("app-finance", "journals_after_close", data_dir, ADMIN)["count"] == 0
    status, payload = http(f"/collections/fin_journals/records/{journal_id}", "PUT",
                           {"occurred_on": "2026-12-01"})
    assert status >= 400                                            # read_only


def test_reopening_a_period_lets_writes_and_composers_date_into_it_again(
        tmp_path, monkeypatch):
    """Reopening is deleting the row (an attributed act). After it, a hand
    write and a composer both date into November normally; what was booked
    in December while November was closed stays where it was (posted is
    final), still flagged, so the reopening does not silently restate it."""
    data_dir = http_books(tmp_path, monkeypatch)
    close(data_dir)
    moved = object_finance.compose_posted_journal(
        data_dir, generated_from="payments/p1", date="2026-11-29", description="Payment",
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    assert moved["redated"]["date"] == DEC_1

    status, payload = http("/collections/fin_closed_periods/records/cp-nov", "DELETE")
    assert status in (200, 204), payload

    status, payload = http("/collections/fin_journals/records", "POST",
                           {"date": "2026-11-29", "description": "by hand"})
    assert status in (200, 201), payload
    natural = object_finance.compose_posted_journal(
        data_dir, generated_from="payments/p2", date="2026-11-29", description="Payment",
        lines=[{"account_id": "cash", "debit_cents": 5}, {"account_id": "cash",
                                                         "credit_cents": 5}],
        owner_id="dan")
    assert "redated" not in natural
    assert by_marker(data_dir, "payments/p2")["date"] == "2026-11-29"
    earlier = by_marker(data_dir, "payments/p1")
    assert (earlier["date"], earlier["period_review"]) == (DEC_1, "pending")


def test_the_schemas_declare_the_lock_for_every_writer():
    """A hook is wired by the schema, and so is a locked check. Pinned so a
    schema edit cannot quietly put the rule back in the HTTP-only hook."""
    for name, reads in (("fin_journals", ["fin_closed_periods"]),
                        ("fin_journal_lines", ["fin_journals", "fin_closed_periods"])):
        schema = json.loads((FINANCE / "schemas" / f"{name}.json").read_text())
        [check] = schema["locked_checks"]
        assert check["name"] == object_finance.PERIOD_CHECK
        assert check["object"] == f"hook_{name}" and check["lock"] == "fin_periods"
        assert sorted(check["reads"]) == sorted(reads)
        assert check["on"] == {"create": True, "update": True, "delete": True}
