"""A year of expenses, run end to end and checked by hand, the way an accountant would.

docs/expense-substantiation.md ends with a year-end checklist. This is that
checklist, run against a made-up 2025 through the real ASGI app with
enforcement on, event handlers on and the change-log replay on -- the
deployment the docs describe. Two employees, ann and bob, spend on client
meals, travel, supplies and entertainment, drive their own cars on business,
and one of bob's claims sits unapproved for months. mia (role:manager)
approves; fin (role:finance) keeps the rates and the fringe register and
runs the reports.

Every expected number below is worked out in the comments beside it, from
the amounts and the operator's data (the seeded categories, a test mileage
rate of 70.00 cents a mile -- test data, not a statement of the IRS rate),
not read back from the code under test. The test then checks the three
things an audit asks: the deductible report adds up, the mileage
reimbursement adds up, and every expense on the books traces to a receipt
(or a mileage log), a purpose and an approval by somebody else -- and the
books (the journals) say the same total.
"""

from __future__ import annotations

import csv
import io

import pytest

import object_change_dispatch
import object_handlers
from scripts.try_package import Sandbox

YEAR_FROM, YEAR_TO = "2025-01-01", "2025-12-31"
RATE = 7000                      # hundredths of a cent per mile: 70.00 cents

MEAL = "expcat_meals_clients"
LODGING = "expcat_travel_lodging"
TRANSPORT = "expcat_travel_transport"
TRAVEL_MEAL = "expcat_travel_meals"
SUPPLIES = "expcat_office_supplies"
FUN = "expcat_entertainment"
MILEAGE = "expcat_mileage"

PURPOSE = "Contract renewal with Acme"
GUESTS = "Jo Park, CFO, Acme (client)"

# (who, day, category, cents, paid_by, receipt?, with purpose/attendees?)
SPENDING = [
    ("ann", "2025-01-14", MEAL, 18640, "company", True),
    ("ann", "2025-04-22", MEAL, 9575, "company", True),
    ("ann", "2025-09-09", MEAL, 6230, "company", False),     # under $75: no receipt needed
    ("ann", "2025-03-03", LODGING, 41200, "company", True),
    ("ann", "2025-03-03", TRANSPORT, 38950, "company", True),
    ("ann", "2025-03-04", TRAVEL_MEAL, 5420, "company", False),
    ("ann", "2025-02-10", SUPPLIES, 12999, "company", True),
    ("ann", "2025-06-18", SUPPLIES, 4310, "company", False),
    ("ann", "2025-11-07", FUN, 24000, "company", True),
    ("bob", "2025-07-15", MEAL, 11111, "company", True),
    ("bob", "2025-10-02", SUPPLIES, 8800, "personal", True),
]
LATE_CLAIM = ("bob", "2025-08-01", TRANSPORT, 15600, "personal", True)

# (who, vehicle, day, start, end, miles-if-no-odometer)
TRIPS = [
    ("ann", "car", "2025-02-03", 12000, 12046, None),     #  46 mi x 70.00 =  3,220
    ("ann", "car", "2025-05-12", 12046, 12187, None),     # 141 mi x 70.00 =  9,870
    ("ann", "car", "2025-08-20", 15000, 15333, None),     # 333 mi x 70.00 = 23,310
    ("bob", "car", "2025-03-09", 30500, 30587, None),     #  87 mi x 70.00 =  6,090
    ("bob", "car", "2025-10-30", None, None, 64),         #  64 mi x 70.00 =  4,480
]
# ann 520 mi = 36,400; bob 151 mi = 10,570; together 671 mi = 46,970 cents.
MILEAGE_TOTAL = 46970

# The deductible report, by hand (seeded categories; half-up once per expense):
#   client meals   18,640 -> 9,320   9,575 -> 4,787.5 -> 4,788   6,230 -> 3,115
#                  11,111 -> 5,555.5 -> 5,556
#                  amount 45,556  deductible 22,779  non-deductible 22,777
#   lodging        41,200 -> 41,200 (100%)
#   transport      38,950 + 15,600 (bob's late claim) = 54,550, all deductible
#   travel meals    5,420 -> 2,710 / 2,710
#   supplies       12,999 + 4,310 + 8,800 = 26,109, all deductible
#   entertainment  24,000 -> 0 / 24,000
#   mileage        46,970, all deductible (5 expenses)
EXPECTED = {
    MEAL: (4, 45556, 22779, 22777),
    LODGING: (1, 41200, 41200, 0),
    TRANSPORT: (2, 54550, 54550, 0),
    TRAVEL_MEAL: (1, 5420, 2710, 2710),
    SUPPLIES: (3, 26109, 26109, 0),
    FUN: (1, 24000, 0, 24000),
    MILEAGE: (5, 46970, 46970, 0),
}
# 45,556 + 41,200 + 54,550 + 5,420 + 26,109 + 24,000 + 46,970 = 243,805
# deductible 22,779 + 41,200 + 54,550 + 2,710 + 26,109 + 0 + 46,970 = 194,318
# non-deductible 22,777 + 2,710 + 24,000 = 49,487; 194,318 + 49,487 = 243,805
TOTAL, DEDUCTIBLE, NONDEDUCTIBLE = 243805, 194318, 49487
# Owed back to staff (paid_by personal): mileage 46,970 + bob's supplies 8,800
# + bob's late claim 15,600 = 71,370; the company card carries the other 172,435.
OWED_TO_STAFF, ON_THE_CARD = 71370, 172435


def ok(answer, status=(200, 201)):
    code, body = answer
    assert code in (status if isinstance(status, tuple) else (status,)), body
    return body


def replay(box):
    for _ in range(10):
        outcome = object_change_dispatch.dispatch_pending(base_dir=box.data_dir, roots=[box.objects_dir])
        assert outcome["errors"] == 0, outcome["results"]
        if not outcome["processed"]:
            return
    raise AssertionError("change dispatch never went quiet")


@pytest.fixture
def year(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    monkeypatch.setenv(object_change_dispatch.ENABLE_ENV, "true")
    object_handlers.invalidate()
    with Sandbox(["app-nav", "app-settings", "app-intake", "app-finance"]) as box:
        for name in ("ann", "bob"):
            box.add_user(name)
        box.add_user("mia", roles=["manager"])
        box.add_user("fin", roles=["finance"])
        assert object_change_dispatch.dispatch_pending(
            base_dir=box.data_dir, roots=[box.objects_dir])["processed"] == 0
        for account_id, kind in (("acct-expense", "expense"), ("acct-card", "liability"),
                                 ("acct-owed", "liability")):
            ok(box.call("admin", "POST", "/collections/fin_accounts/records",
                        {"id": account_id, "name": account_id, "account_type": kind}))
        for key, value in (("expenses.journal.expense_account", "acct-expense"),
                           ("expenses.journal.paid_account", "acct-card"),
                           ("expenses.journal.reimbursable_account", "acct-owed")):
            ok(box.call("admin", "POST", "/collections/app_settings/records", {"key": key, "value": value}))
        ok(box.call("fin", "POST", "/collections/mileage_rates/records", {
            "year": 2025, "rate_hundredths_cent": RATE, "owner_id": "fin",
            "source_url": "https://www.irs.gov/tax-professionals/standard-mileage-rates",
            "source_date": "2024-12-19", "notes": "test data"}))
        yield box
    object_handlers.invalidate()


def file_expense(box, who, day, category, cents, paid_by, receipt):
    body = {"description": f"{category} {day}", "incurred_on": day, "amount_cents": cents,
            "category_id": category, "paid_by": paid_by, "billable": False,
            "business_purpose": PURPOSE, "attendees": GUESTS, "location": "Austin",
            "owner_id": who}
    if receipt:
        body["receipt_scan_id"] = ok(box.call(who, "POST", "/collections/scans/records", {
            "filename": f"{day}-{cents}.jpg", "status": "extracted", "owner_id": who}))["record"]["id"]
    record = ok(box.call(who, "POST", "/collections/expenses/records", body))["record"]
    ok(box.call(who, "PUT", f"/collections/expenses/records/{record['id']}", {"status": "submitted"}))
    return record["id"]


def approve(box, expense_id):
    return ok(box.call("mia", "PUT", f"/collections/expenses/records/{expense_id}",
                       {"status": "approved"}))["record"]


def test_a_year_of_expenses_adds_up_and_every_one_traces_to_its_evidence(year):
    box = year

    # --- the year's spending, each submitted by its spender, approved by mia
    for entry in SPENDING:
        approve(box, file_expense(box, *entry))
    late = file_expense(box, *LATE_CLAIM)

    # Noise that must not reach the books: a draft, and a rejected claim.
    draft = file_expense(box, "ann", "2025-12-20", SUPPLIES, 999, "company", False)
    ok(box.call("mia", "PUT", f"/collections/expenses/records/{draft}", {"status": "rejected"}))
    ok(box.call("ann", "POST", "/collections/expenses/records", {
        "description": "never submitted", "incurred_on": "2025-12-30", "amount_cents": 777,
        "category_id": SUPPLIES, "owner_id": "ann"}))

    # --- bob's claim, months old and still not approved, is on the queue
    queue = {row["id"]: row for row in ok(box.call("mia", "GET", "/objects/action_nav_entries"))["attention"]}
    late_queue = queue["expenses_past_accountable_window"]
    # bob's 15,600 submitted claim, plus ann's 777 draft from December 2025 --
    # both spent more than 60 days before today.
    assert late_queue["count"] == 2
    assert late_queue["detail"].startswith("163.77 spent and still not approved")
    assert "accountant" in late_queue["detail"]
    approve(box, late)

    # --- mileage: two personal cars, five trips, one mistake of each kind refused
    cars = {}
    for who in ("ann", "bob"):
        cars[who] = ok(box.call(who, "POST", "/collections/vehicles/records", {
            "name": f"{who}'s car", "ownership": "personal", "owner_id": who}))["record"]["id"]
    trip_ids = []
    for who, _car, day, start, end, miles in TRIPS:
        body = {"vehicle_id": cars[who], "trip_date": day, "from_place": "Office",
                "to_place": "Client site", "business_purpose": f"Site visit {day}", "owner_id": who}
        if start is None:
            body["miles"] = miles
        else:
            body.update(start_odometer=start, end_odometer=end)
        log = ok(box.call(who, "POST", "/collections/mileage_logs/records", body))["record"]
        ok(box.call(who, "PUT", f"/collections/mileage_logs/records/{log['id']}", {"status": "submitted"}))
        ok(box.call("mia", "PUT", f"/collections/mileage_logs/records/{log['id']}", {"status": "approved"}))
        trip_ids.append(log["id"])
    overlap = box.call("ann", "POST", "/collections/mileage_logs/records", {
        "vehicle_id": cars["ann"], "trip_date": "2025-06-01", "start_odometer": 12100,
        "end_odometer": 12200, "from_place": "Office", "to_place": "X",
        "business_purpose": "Double-counted", "owner_id": "ann"})
    assert overlap[0] == 409 and "overlaps" in overlap[1]["error"]
    backwards = box.call("bob", "POST", "/collections/mileage_logs/records", {
        "vehicle_id": cars["bob"], "trip_date": "2025-06-01", "start_odometer": 31000,
        "end_odometer": 30990, "from_place": "Office", "to_place": "X",
        "business_purpose": "Typo", "owner_id": "bob"})
    assert backwards[0] == 400

    replay(box)          # storage-level writes (the mileage expenses) reach their handlers

    # --- the mileage reimbursement adds up by hand
    logs = ok(box.call("fin", "GET", "/collections/mileage_logs/records?limit=100"))["records"]
    assert sum(int(log["miles"]) for log in logs) == 671
    assert sum(int(log["reimbursement_cents"]) for log in logs) == MILEAGE_TOTAL
    expenses = ok(box.call("fin", "GET", "/collections/expenses/records?limit=500"))["records"]
    mileage = [e for e in expenses if e["generated_from"].startswith("mileage_logs/")]
    assert len(mileage) == 5 and sum(int(e["amount_cents"]) for e in mileage) == MILEAGE_TOTAL
    assert {e["owner_id"] for e in mileage} == {"ann", "bob"}
    assert sum(int(e["amount_cents"]) for e in mileage if e["owner_id"] == "ann") == 36400
    assert sum(int(e["amount_cents"]) for e in mileage if e["owner_id"] == "bob") == 10570

    # --- the deductible report adds up by hand
    report = ok(box.call("fin", "GET",
                         f"/objects/action_expense_report?from={YEAR_FROM}&to={YEAR_TO}&period=year"))
    by_category = {row["category_id"]: row for row in report["by_category"]}
    assert set(by_category) == set(EXPECTED)
    for category, (count, amount, deductible, nondeductible) in EXPECTED.items():
        row = by_category[category]
        assert (row["count"], row["amount_cents"], row["deductible_cents"],
                row["nondeductible_cents"], row["unclassified_cents"]) == (
            count, amount, deductible, nondeductible, 0), category
    assert report["totals"] == {"count": 17, "amount_cents": TOTAL, "deductible_cents": DEDUCTIBLE,
                                "nondeductible_cents": NONDEDUCTIBLE, "unclassified_cents": 0}
    assert report["gaps"] == []
    quarterly = ok(box.call("fin", "GET",
                            f"/objects/action_expense_report?from={YEAR_FROM}&to={YEAR_TO}&period=quarter"))
    assert sum(row["amount_cents"] for row in quarterly["by_period"]) == TOTAL
    assert [row["period"] for row in quarterly["by_period"]] == ["2025-Q1", "2025-Q2", "2025-Q3", "2025-Q4"]
    code, text = box.call("fin", "GET",
                          f"/objects/action_expense_report?from={YEAR_FROM}&to={YEAR_TO}&period=month&format=csv")
    assert code == 200
    rows = list(csv.DictReader(io.StringIO(text)))
    assert sum(int(r["deductible_cents"]) for r in rows) == DEDUCTIBLE
    assert sum(int(r["nondeductible_cents"]) for r in rows) == NONDEDUCTIBLE

    # --- every expense on the books traces to its evidence, purpose and approval
    on_books = [e for e in expenses if e["status"] in ("approved", "billed")]
    assert len(on_books) == 17
    logs_by_id = {log["id"]: log for log in logs}
    for expense in on_books:
        assert expense["approved_by"] and expense["approved_by"] != expense["owner_id"], expense["id"]
        assert expense["business_purpose"], expense["id"]
        if expense["attendees_required"] == "true":
            assert expense["attendees"], expense["id"]
        if expense["generated_from"].startswith("mileage_logs/"):
            log = logs_by_id[expense["generated_from"].split("/", 1)[1]]
            assert log["status"] == "approved" and log["approved_by"] == expense["approved_by"]
            assert log["reimbursement_cents"] == expense["amount_cents"]
            assert log["owner_id"] == expense["owner_id"]
            continue
        if expense["receipt_required"] == "true":
            receipt = ok(box.call("fin", "GET", f"/collections/scans/records/{expense['receipt_scan_id']}"))["record"]
            assert receipt["owner_id"] == expense["owner_id"]
        else:
            assert int(expense["amount_cents"]) <= 7499, expense["id"]   # the seeded threshold

    # --- the books say the same: one live journal per expense, by who paid
    journals = ok(box.call("admin", "GET", "/collections/fin_journals/records?limit=500"))["records"]
    booked = {j["generated_from"] for j in journals if j["generated_from"].startswith("expenses/")}
    assert booked == {f"expenses/{e['id']}" for e in on_books}
    assert not [j for j in journals if j["generated_from"].startswith("reversal:")]
    lines = ok(box.call("admin", "GET", "/collections/fin_journal_lines/records?limit=1000"))["records"]
    debit = {}
    credit = {}
    for line in lines:
        debit[line["account_id"]] = debit.get(line["account_id"], 0) + int(line["debit_cents"] or 0)
        credit[line["account_id"]] = credit.get(line["account_id"], 0) + int(line["credit_cents"] or 0)
    assert debit.get("acct-expense") == TOTAL
    assert credit.get("acct-owed") == OWED_TO_STAFF
    assert credit.get("acct-card") == ON_THE_CARD
    assert OWED_TO_STAFF + ON_THE_CARD == TOTAL

    # --- the queue is clear once the late claim is approved; the draft remains
    queue = {row["id"]: row for row in ok(box.call("mia", "GET", "/objects/action_nav_entries"))["attention"]}
    assert queue["expenses_past_accountable_window"]["count"] == 1     # ann's never-submitted draft

    # --- and the fringe benefit goes to payroll as recorded
    ok(box.call("fin", "POST", "/collections/fringe_benefits/records", {
        "employee_id": "E-2", "employee_name": "Bob", "benefit_type": "gift_card_or_cash_equivalent",
        "period_start": "2025-12-19", "period_end": "2025-12-19", "value_cents": 10000,
        "taxable": "yes", "valuation_method": "face value", "source": "holiday gift card receipt",
        "owner_id": "fin"}))
    export = ok(box.call("fin", "GET", f"/objects/action_fringe_export?from={YEAR_FROM}&to={YEAR_TO}"))
    assert (export["count"], export["total_value_cents"], export["taxable_value_cents"]) == (1, 10000, 10000)
