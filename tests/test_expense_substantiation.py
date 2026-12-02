"""Expenses that hold up in an audit: categories, stamps, receipts, the report.

An expense an auditor can accept says what it was for, who was there when
that matters, links the receipt when the amount calls for one, names who
approved it, and says how much of it the books treat as deductible. Each of
those is per KIND of spending, and the kinds and their numbers are the
operator's data (expense_categories), never a constant: the rules change and
a hard-coded 50% is wrong the year it changes.

Every flow here goes through the real ASGI app with enforcement on
(scripts/try_package.Sandbox), as the people it is about: ann spends, mia
(role:manager) approves, fin (role:finance) reports, bob is somebody else.
The writers below the hook (confirm_scan, a storage-level create) are
driven too, because a rule the hook alone enforced would be a rule any
writer below it could skip.

Not tax advice; the seeded percentages are a starting point the docs page
(docs/expense-substantiation.md) tells the operator to check.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

import object_expense_rules as rules
import object_handlers
import object_records
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
FINANCE = ROOT / "packages" / "app-finance"
RECORDS = "/collections/expenses/records"
MEAL = "expcat_meals_clients"
SUPPLIES = "expcat_office_supplies"
LODGING = "expcat_travel_lodging"
FUN = "expcat_entertainment"


@pytest.fixture
def box(monkeypatch):
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    object_handlers.invalidate()
    with Sandbox(["app-nav", "app-settings", "app-intake", "app-finance"]) as sandbox:
        sandbox.add_user("ann")
        sandbox.add_user("bob")
        sandbox.add_user("mia", roles=["manager"])
        sandbox.add_user("fin", roles=["finance"])
        for account_id, name, kind in (("acct-meals", "Meals", "expense"),
                                       ("acct-general", "General expense", "expense"),
                                       ("acct-card", "Card clearing", "liability"),
                                       ("acct-owed", "Owed to staff", "liability")):
            # finance keeps the chart of accounts, so it may point a
            # category at one (expense_categories.account_id requires update)
            ok(sandbox.call("admin", "POST", "/collections/fin_accounts/records",
                            {"id": account_id, "name": name, "account_type": kind,
                             "owner_id": "fin"}))
        for key, value in (("expenses.journal.expense_account", "acct-general"),
                           ("expenses.journal.paid_account", "acct-card"),
                           ("expenses.journal.reimbursable_account", "acct-owed")):
            ok(sandbox.call("admin", "POST", "/collections/app_settings/records",
                            {"key": key, "value": value}))
        yield sandbox
    object_handlers.invalidate()


def days_ago(n):
    return (date.today() - timedelta(days=n)).isoformat()


def ok(answer, status=(200, 201)):
    code, body = answer
    assert code in (status if isinstance(status, tuple) else (status,)), body
    return body


def refused(answer, status):
    code, body = answer
    assert code == status, body
    return body.get("error") if isinstance(body, dict) else body


def scan(box, owner="ann", name="receipt.jpg"):
    return ok(box.call(owner, "POST", "/collections/scans/records",
                       {"filename": name, "status": "extracted", "owner_id": owner}))["record"]["id"]


def spend(box, who="ann", **fields):
    body = {"description": "Lunch with Jo Park", "incurred_on": "2025-03-04",
            "amount_cents": 12000, "owner_id": who, **fields}
    return ok(box.call(who, "POST", RECORDS, body))["record"]


def put(box, who, expense_id, changes):
    return box.call(who, "PUT", f"{RECORDS}/{expense_id}", changes)


def full_meal(box, who="ann", amount=12000, **extra):
    return spend(box, who, category_id=MEAL, amount_cents=amount,
                 business_purpose="Renewal terms for the Acme contract",
                 attendees="Jo Park, CFO, Acme (client)", location="Bistro, Austin",
                 receipt_scan_id=scan(box, who), **extra)


def approved_meal(box, **extra):
    record = full_meal(box, **extra)
    ok(put(box, "ann", record["id"], {"status": "submitted"}))
    return ok(put(box, "mia", record["id"], {"status": "approved"}))["record"]


# --- the categories are data with sources ------------------------------------

def test_every_seeded_category_names_its_source_and_its_numbers_are_whole():
    """The numbers are operator data; the source beside each is what makes a
    number reviewable rather than folklore."""
    lines = (FINANCE / "seed" / "expense_categories.tsv").read_text().splitlines()
    header = lines[0].split("\t")
    rows = [dict(zip(header, line.split("\t"))) for line in lines[1:]]
    assert {row["id"] for row in rows} >= {MEAL, LODGING, SUPPLIES, FUN, "expcat_mileage"}
    for row in rows:
        assert "accountant" in row["notes"], row["id"]
        assert any(cite in row["notes"] for cite in ("IRC", "Publication", "Reg.")), row["id"]
        assert 0 <= int(row["deductible_bps"]) <= 10000
        assert row["receipt_required_over_cents"] == "" or int(row["receipt_required_over_cents"]) >= 0
    by_id = {row["id"]: row for row in rows}
    assert by_id[MEAL]["deductible_bps"] == "5000"
    assert (by_id[MEAL]["requires_business_purpose"], by_id[MEAL]["requires_attendees"]) == ("true", "true")
    assert by_id[SUPPLIES]["deductible_bps"] == "10000"
    assert by_id[FUN]["deductible_bps"] == "0"


def test_no_rate_or_threshold_is_a_constant_in_code():
    """A literal 5000, 7499 or a mileage rate in the rules module would be a
    policy hidden from the operator. The only numbers it may hold are
    arithmetic: date slicing, quarters, cents per dollar, basis points per
    whole."""
    import ast
    tree = ast.parse((ROOT / "object_expense_rules.py").read_text())
    numbers = {node.value for node in ast.walk(tree)
               if isinstance(node, ast.Constant) and type(node.value) is int}
    assert numbers <= {0, 1, 2, 3, 4, 5, 7, 10, 100, 10_000}, numbers


def test_a_claimant_reads_the_categories_and_cannot_change_them(box):
    assert ok(box.call("ann", "GET", "/collections/expense_categories/records"))["total"] >= 7
    refused(box.call("ann", "PUT", f"/collections/expense_categories/records/{MEAL}",
                     {"deductible_bps": 10000}), 403)
    refused(box.call("ann", "POST", "/collections/expense_categories/records",
                     {"name": "Mine", "deductible_bps": 10000, "owner_id": "ann"}), 403)
    refused(box.call("mia", "PUT", f"/collections/expense_categories/records/{MEAL}",
                     {"deductible_bps": 10000}), 403)


def test_finance_edits_the_policy_and_nobody_deletes_it_but_an_admin(box):
    ok(box.call("fin", "PUT", f"/collections/expense_categories/records/{SUPPLIES}",
                {"notes": "Checked with our CPA 2026-11-30."}))
    created = ok(box.call("fin", "POST", "/collections/expense_categories/records",
                          {"name": "Conference fees", "deductible_bps": 10000, "owner_id": "fin"}))
    refused(box.call("fin", "DELETE",
                     f"/collections/expense_categories/records/{created['record']['id']}"), 403)
    ok(box.call("admin", "DELETE",
                f"/collections/expense_categories/records/{created['record']['id']}"))


# --- stamping and the requirements --------------------------------------------

def test_a_categorised_expense_is_stamped_with_what_its_category_requires(box):
    record = spend(box, category_id=MEAL)
    assert rules.stamps_of(record) == {
        "receipt_required": "true", "purpose_required": "true", "attendees_required": "true",
        "deductible_bps": "5000", "deductible_cents": "6000"}
    supplies = spend(box, category_id=SUPPLIES, amount_cents=2999)
    assert rules.stamps_of(supplies) == {
        "receipt_required": "false", "purpose_required": "false", "attendees_required": "false",
        "deductible_bps": "10000", "deductible_cents": "2999"}


def test_a_client_meal_cannot_be_submitted_without_purpose_attendees_and_receipt(box):
    record = spend(box, category_id=MEAL)
    assert "business_purpose" in refused(put(box, "ann", record["id"], {"status": "submitted"}), 400)
    ok(put(box, "ann", record["id"], {"business_purpose": "Renewal terms"}))
    assert "attendees" in refused(put(box, "ann", record["id"], {"status": "submitted"}), 400)
    ok(put(box, "ann", record["id"], {"attendees": "Jo Park, CFO, Acme"}))
    assert "receipt_scan_id" in refused(put(box, "ann", record["id"], {"status": "submitted"}), 400)
    ok(put(box, "ann", record["id"], {"receipt_scan_id": scan(box)}))
    assert ok(put(box, "ann", record["id"], {"status": "submitted"}))["record"]["status"] == "submitted"


def test_the_receipt_threshold_is_strictly_over_the_operators_number(box):
    """7499 in the category: $74.99 needs no receipt, $75.00 does."""
    at = spend(box, category_id=SUPPLIES, amount_cents=7499)
    over = spend(box, category_id=SUPPLIES, amount_cents=7500)
    assert (at["receipt_required"], over["receipt_required"]) == ("false", "true")
    ok(put(box, "ann", at["id"], {"status": "submitted"}))
    refused(put(box, "ann", over["id"], {"status": "submitted"}), 400)
    lodging = spend(box, category_id=LODGING, amount_cents=1, business_purpose="Austin trip")
    assert lodging["receipt_required"] == "true"          # threshold 0: every amount


def test_blanking_the_purpose_of_a_submitted_expense_is_refused(box):
    record = full_meal(box)
    ok(put(box, "ann", record["id"], {"status": "submitted"}))
    refused(put(box, "ann", record["id"], {"business_purpose": ""}), 400)


def test_raising_the_amount_restamps_and_can_make_a_receipt_required(box):
    record = spend(box, category_id=SUPPLIES, amount_cents=1000)
    assert record["receipt_required"] == "false"
    changed = ok(put(box, "ann", record["id"], {"amount_cents": 20000}))["record"]
    assert (changed["receipt_required"], changed["deductible_cents"]) == ("true", "20000")


def test_a_client_cannot_stamp_its_own_deductible_share(box):
    """Sent through the API, a forged stamp is overwritten by the hook."""
    record = spend(box, category_id=FUN, deductible_bps=10000, deductible_cents=12000)
    assert (record["deductible_bps"], record["deductible_cents"]) == ("0", "0")


def test_an_inactive_category_cannot_be_chosen(box):
    ok(box.call("fin", "PUT", f"/collections/expense_categories/records/{FUN}", {"active": False}))
    assert "no longer in use" in refused(
        box.call("ann", "POST", RECORDS, {"description": "Game", "incurred_on": "2025-05-01",
                                          "amount_cents": 5000, "category_id": FUN,
                                          "owner_id": "ann"}), 409)


def test_the_approval_restamps_from_the_category_as_it_stands_then(box):
    """Policy tightened between submit and approve: the approval is judged by
    the policy at approval, and refused until the expense meets it."""
    record = spend(box, category_id=SUPPLIES, amount_cents=3000)
    ok(put(box, "ann", record["id"], {"status": "submitted"}))
    ok(box.call("fin", "PUT", f"/collections/expense_categories/records/{SUPPLIES}",
                {"requires_business_purpose": True, "deductible_bps": 9000}))
    assert "business_purpose" in refused(put(box, "mia", record["id"], {"status": "approved"}), 400)


def test_editing_a_category_restates_nothing_already_approved(box):
    record = approved_meal(box)
    assert (record["deductible_bps"], record["deductible_cents"]) == ("5000", "6000")
    ok(box.call("fin", "PUT", f"/collections/expense_categories/records/{MEAL}",
                {"deductible_bps": 10000, "requires_attendees": False}))
    again = ok(box.call("ann", "GET", f"{RECORDS}/{record['id']}"))["record"]
    assert (again["deductible_bps"], again["deductible_cents"]) == ("5000", "6000")
    # ...and the later edit does not block what happens to it next.
    ok(put(box, "mia", record["id"], {"status": "rejected"}))


def test_nobody_approves_their_own_meal_and_approval_freezes_the_substantiation(box):
    record = full_meal(box)
    ok(put(box, "ann", record["id"], {"status": "submitted"}))
    refused(put(box, "ann", record["id"], {"status": "approved"}), 403)
    approved = ok(put(box, "mia", record["id"], {"status": "approved"}))["record"]
    assert approved["approved_by"] == "mia"
    body = box.call("mia", "PUT", f"{RECORDS}/{record['id']}", {"attendees": "Somebody else"})
    assert body[0] == 409 and body[1]["code"] == "record_locked"


def test_approval_posts_the_journal_to_the_categorys_account(box):
    ok(box.call("fin", "PUT", f"/collections/expense_categories/records/{MEAL}",
                {"account_id": "acct-meals"}))
    record = approved_meal(box, paid_by="personal")
    journals = ok(box.call("admin", "GET",
                           f"/collections/fin_journals/records?generated_from=expenses/{record['id']}"))
    assert journals["total"] == 1
    lines = ok(box.call("admin", "GET",
                        f"/collections/fin_journal_lines/records?journal_id={journals['records'][0]['id']}"))
    shape = sorted((l["account_id"], l["debit_cents"], l["credit_cents"]) for l in lines["records"])
    assert shape == [("acct-meals", "12000", "0"), ("acct-owed", "0", "12000")]


# --- the receipt link ---------------------------------------------------------

def test_a_receipt_is_a_scan_its_citer_may_act_on_and_substantiates_one_claim(box):
    annes = scan(box, "ann")
    # bob cannot cite ann's receipt (he may not even see it: answered as missing)
    assert "missing" in refused(box.call("bob", "POST", RECORDS, {
        "description": "x", "incurred_on": "2025-01-02", "amount_cents": 100,
        "receipt_scan_id": annes, "owner_id": "bob"}), 400)
    spend(box, amount_cents=100, receipt_scan_id=annes)
    code, body = box.call("ann", "POST", RECORDS, {
        "description": "again", "incurred_on": "2025-01-02", "amount_cents": 100,
        "receipt_scan_id": annes, "owner_id": "ann"})
    assert code == 409 and body["code"] == "unique_violation"


def test_the_approver_can_read_the_receipt_the_expense_cites(box):
    record = full_meal(box)
    ok(box.call("mia", "GET", f"/collections/scans/records/{record['receipt_scan_id']}"))
    ok(box.call("fin", "GET", f"/collections/scans/records/{record['receipt_scan_id']}"))
    assert box.call("bob", "GET", f"/collections/scans/records/{record['receipt_scan_id']}")[0] in (403, 404)


def test_confirming_a_scan_links_it_and_stamps_the_category(box):
    scan_id = ok(box.call("ann", "POST", "/collections/scans/records", {
        "filename": "bistro.jpg", "status": "extracted", "owner_id": "ann",
        "extracted": json.dumps({"vendor": "Bistro", "total_cents": 8800, "date": "2025-06-01"})}))["record"]["id"]
    result = ok(box.call("ann", "POST", "/objects/action_confirm_scan", {
        "scan_id": scan_id, "category_id": MEAL, "business_purpose": "Pipeline review",
        "attendees": "Sam Lee, Beta Co (prospect)", "location": "Bistro"}))
    expense = ok(box.call("ann", "GET", f"{RECORDS}/{result['expense_id']}"))["record"]
    assert expense["receipt_scan_id"] == scan_id and expense["receipt_ref"] == f"scans/{scan_id}"
    assert (expense["deductible_cents"], expense["attendees_required"]) == ("4400", "true")
    ok(put(box, "ann", expense["id"], {"status": "submitted"}))


def test_a_writer_below_the_hook_cannot_skip_the_category_rules(box):
    """The locked check, for every writer: an unstamped or mis-stamped
    categorised expense is refused inside the write lock."""
    base = box.data_dir
    roots = [box.objects_dir]
    row = {"description": "dinner", "incurred_on": "2025-02-02", "amount_cents": "9000",
           "category_id": MEAL, "status": "draft", "owner_id": "ann"}
    with pytest.raises(object_records.CheckRefusedError, match="stamps do not match"):
        object_records.create_collection_record("expenses", dict(row), base_dir=base, roots=roots)
    forged = {**row, **rules.category_stamps({"deductible_bps": "10000"}, "9000")}
    with pytest.raises(object_records.CheckRefusedError, match="do not match"):
        object_records.create_collection_record("expenses", forged, base_dir=base, roots=roots)
    category = object_records.get_collection_record("expense_categories", MEAL, base_dir=base)
    honest = {**row, **rules.category_stamps(category, "9000")}
    created = object_records.create_collection_record("expenses", honest, base_dir=base, roots=roots)
    assert created["deductible_cents"] == "4500"
    # and submitting it without the purpose the stamp requires is refused declaratively
    with pytest.raises(object_records.InvalidRecordPayloadError, match="business_purpose"):
        object_records.update_collection_record("expenses", created["id"], {"status": "submitted"},
                                                base_dir=base, roots=roots)


def test_an_expense_with_no_category_is_unaffected(box):
    """Rows from before 0.19.0, and anybody who does not categorise: no
    stamps, no new requirement, the old approval flow untouched."""
    record = spend(box)
    assert rules.stamps_of(record) == rules.blank_stamps() or not any(rules.stamps_of(record).values())
    ok(put(box, "ann", record["id"], {"status": "submitted"}))
    ok(put(box, "mia", record["id"], {"status": "approved"}))


# --- the report ---------------------------------------------------------------

def test_the_report_splits_deductible_by_period_and_category_checked_by_hand(box):
    approved_meal(box, amount=12000)                                    # Q1, 50%: 6000 / 6000
    approved_meal(box, amount=8001, incurred_on="2025-03-30")          # Q1, 50%: 4001 / 4000 (half-up)
    supplies = spend(box, category_id=SUPPLIES, amount_cents=4550, incurred_on="2025-04-10")
    ok(put(box, "ann", supplies["id"], {"status": "submitted"}))
    ok(put(box, "mia", supplies["id"], {"status": "approved"}))        # Q2, 100%
    game = spend(box, category_id=FUN, amount_cents=6000, incurred_on="2025-05-20",
                 business_purpose="Client hospitality", attendees="Jo Park, Acme")
    ok(put(box, "ann", game["id"], {"status": "submitted"}))
    ok(put(box, "mia", game["id"], {"status": "approved"}))            # Q2, 0%
    plain = spend(box, amount_cents=1234, incurred_on="2025-05-21")
    ok(put(box, "ann", plain["id"], {"status": "submitted"}))
    ok(put(box, "mia", plain["id"], {"status": "approved"}))           # Q2, unclassified
    spend(box, category_id=SUPPLIES, amount_cents=999, incurred_on="2025-05-22")   # draft: not on the books

    report = ok(box.call("fin", "GET", "/objects/action_expense_report?from=2025-01-01&to=2025-12-31&period=quarter"))
    rows = {(r["period"], r["category_id"]): r for r in report["rows"]}
    assert rows[("2025-Q1", MEAL)] == {**rows[("2025-Q1", MEAL)], "count": 2, "amount_cents": 20001,
                                        "deductible_cents": 10001, "nondeductible_cents": 10000,
                                        "unclassified_cents": 0}
    assert (rows[("2025-Q2", SUPPLIES)]["deductible_cents"], rows[("2025-Q2", SUPPLIES)]["nondeductible_cents"]) == (4550, 0)
    assert (rows[("2025-Q2", FUN)]["deductible_cents"], rows[("2025-Q2", FUN)]["nondeductible_cents"]) == (0, 6000)
    assert rows[("2025-Q2", "")]["unclassified_cents"] == 1234
    assert report["totals"] == {"count": 5, "amount_cents": 20001 + 4550 + 6000 + 1234,
                                "deductible_cents": 10001 + 4550, "nondeductible_cents": 10000 + 6000,
                                "unclassified_cents": 1234}
    assert [g["missing"] for g in report["gaps"]] == [["category"]]
    assert "accountant" in report["note"]
    csv_code, csv_body = box.call("fin", "GET", "/objects/action_expense_report?from=2025-01-01&period=year&format=csv")
    assert csv_code == 200 and csv_body.splitlines()[0].startswith("period,category_id")


def test_the_report_shows_each_person_only_what_they_may_read(box):
    approved_meal(box)
    bobs = spend(box, "bob", amount_cents=500, incurred_on="2025-03-05")
    ok(put(box, "bob", bobs["id"], {"status": "submitted"}))
    ok(put(box, "mia", bobs["id"], {"status": "approved"}))
    url = "/objects/action_expense_report?period=year"
    assert ok(box.call("ann", "GET", url))["totals"]["amount_cents"] == 12000
    assert ok(box.call("bob", "GET", url))["totals"]["amount_cents"] == 500
    assert ok(box.call("fin", "GET", url))["totals"]["amount_cents"] == 12500
    assert ok(box.call("mia", "GET", url))["totals"]["amount_cents"] == 12500
    assert box.call("anon", "GET", url)[0] in (401, 403)
    refused(box.call("ann", "GET", url + "&period=fortnight"), 400)


# --- what needs somebody ------------------------------------------------------

def _attention(box, who):
    body = ok(box.call(who, "GET", "/objects/action_nav_entries"))
    return {row["id"]: row for row in body.get("attention", [])}


def test_drafts_missing_receipt_or_purpose_and_stale_claims_are_counted_for_their_owner(box):
    spend(box, category_id=MEAL, incurred_on=days_ago(3))                 # missing both, recent
    old = full_meal(box, incurred_on="2025-01-15")
    ok(put(box, "ann", old["id"], {"status": "submitted"}))               # complete, but 60+ days old
    mine = _attention(box, "ann")
    assert mine["expenses_missing_receipt"]["count"] == 1
    assert mine["expenses_missing_purpose"]["count"] == 1
    assert mine["expenses_past_accountable_window"]["count"] == 1
    assert "accountant" in mine["expenses_past_accountable_window"]["detail"]
    assert _attention(box, "mia")["expenses_past_accountable_window"]["count"] == 1
    assert "expenses_missing_receipt" not in _attention(box, "bob")


def test_the_accountable_plan_window_is_a_setting(box):
    full = full_meal(box, incurred_on=days_ago(41))
    ok(put(box, "ann", full["id"], {"status": "submitted"}))
    assert "expenses_past_accountable_window" not in _attention(box, "ann")
    ok(box.call("admin", "POST", "/collections/app_settings/records",
                {"key": "expenses.accountable_plan_days", "value": "30"}))
    assert _attention(box, "ann")["expenses_past_accountable_window"]["count"] == 1


# --- the upgrade --------------------------------------------------------------

BEFORE = "9f84876"      # app-finance 0.18.1 / app-intake 0.5.2, the last release before categories


def _drop_dead_keys(packages: Path) -> None:
    """Take out of an old package tree the two keys that never did anything
    (denominations.json's field `maxlength`, unit_prices.json's root `label`).
    The installer now refuses a key DRON does not define, and they were taken
    out of the shipped files for that reason; removing them changes nothing
    the old version did, because the loader dropped both."""
    for path in packages.glob("*/schemas/*.json"):
        schema = json.loads(path.read_text(encoding="utf-8"))
        changed = schema.pop("label", None) is not None
        for field in schema.get("fields", []):
            changed = field.pop("maxlength", None) is not None or changed
        if changed:
            path.write_text(json.dumps(schema), encoding="utf-8")


def test_an_upgrade_leaves_expenses_written_before_it_working(tmp_path, monkeypatch):
    """Install the packages as they shipped before 0.19.0, write expenses the
    old way (a submitted one, an approved one, a draft from a confirmed
    scan), upgrade over the same data, and carry each on: the submitted one
    is approved, the approved one rejected, and the old draft categorised
    and submitted under the new rules. Nothing written before the upgrade is
    refused for lacking what did not exist when it was written."""
    import subprocess
    import tarfile

    archive = subprocess.run(
        ["git", "archive", BEFORE, "packages"], cwd=ROOT, capture_output=True)
    if archive.returncode != 0:
        pytest.skip(f"{BEFORE} is not in this checkout")
    old = tmp_path / "old"
    old.mkdir()
    import io
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(old, filter="data")
    _drop_dead_keys(old / "packages")
    names = ("app-nav", "app-settings", "app-views", "app-entities", "app-intake", "app-finance")
    monkeypatch.setenv("DBBASIC_ENABLE_EVENT_HANDLERS", "true")
    object_handlers.invalidate()
    with Sandbox(["app-nav", "app-settings", "app-intake", "app-finance"],
                 packages_dir=old / "packages") as box:
        box.add_user("ann")
        box.add_user("mia", roles=["manager"])
        legacy = {}
        for key in ("submitted", "approved", "draft"):
            record = ok(box.call("ann", "POST", RECORDS, {
                "description": f"old {key}", "incurred_on": "2025-02-02", "amount_cents": 15000,
                "receipt_ref": "shoebox #4", "owner_id": "ann"}))["record"]
            if key != "draft":
                ok(put(box, "ann", record["id"], {"status": "submitted"}))
            if key == "approved":
                ok(put(box, "mia", record["id"], {"status": "approved"}))
            legacy[key] = record["id"]

        box.packages_dir = ROOT / "packages"
        for name in names:
            box.reinstall(name)
        object_handlers.invalidate()

        ok(put(box, "mia", legacy["submitted"], {"status": "approved"}))
        ok(put(box, "mia", legacy["approved"], {"status": "rejected"}))
        assert ok(box.call("ann", "GET", f"{RECORDS}/{legacy['approved']}"))["record"]["receipt_ref"] == "shoebox #4"
        # The old draft, categorised now, meets the new rules like any other.
        ok(put(box, "ann", legacy["draft"], {"category_id": SUPPLIES}))
        assert "receipt_scan_id" in refused(put(box, "ann", legacy["draft"], {"status": "submitted"}), 400)
        ok(put(box, "ann", legacy["draft"], {"receipt_scan_id": scan(box)}))
        ok(put(box, "ann", legacy["draft"], {"status": "submitted"}))
        report = ok(box.call("ann", "GET", "/objects/action_expense_report?period=year"))
        assert report["totals"]["unclassified_cents"] == 15000     # the one approved after the upgrade
        assert [gap["missing"] for gap in report["gaps"]] == [["category"]]
    object_handlers.invalidate()
