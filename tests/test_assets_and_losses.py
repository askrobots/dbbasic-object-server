"""Fixed assets, depreciation, disposals, improvements vs repairs, loss
events and decimal stock -- every flow through the real ASGI app.

Each test builds a throwaway box (scripts/try_package.Sandbox: app-assets
and its dependencies installed, permission enforcement on) and acts as a
person would: through /collections/* and /objects/*. Reads that check the
books afterwards go through object_finance (the same fold the trial-balance
page uses), scoped to the owner.

The money in these tests is checked against numbers worked out by hand in
the comments beside them, not against the code's own output: a test that
asserts whatever the function returned proves only that it returned it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import object_assets
import object_execution
import object_finance
import object_records
import python_object_runtime
from scripts.try_package import Sandbox

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "app-assets"

ACCOUNTS = [
    ("Cash", "asset", "1000"), ("Equipment", "asset", "1500"),
    ("Accumulated depreciation", "asset", "1590"), ("Inventory", "asset", "1300"),
    ("Insurance receivable", "asset", "1200"), ("Owner equity", "equity", "3000"),
    ("Gain on disposal", "income", "4900"), ("Insurance recoveries", "income", "4910"),
    ("Depreciation expense", "expense", "6100"), ("Repairs", "expense", "6200"),
    ("Loss on disposal", "expense", "6900"), ("Shrinkage", "expense", "5100"),
    ("Spoilage", "expense", "5110"), ("Evaporation", "expense", "5120"),
    ("Theft losses", "expense", "6910"),
]
SETTINGS = {
    "assets.journal.cost_account": "Equipment",
    "assets.journal.accumulated_account": "Accumulated depreciation",
    "assets.journal.depreciation_account": "Depreciation expense",
    "assets.journal.funding_account": "Cash",
    "assets.journal.proceeds_account": "Cash",
    "assets.journal.gain_account": "Gain on disposal",
    "assets.journal.loss_account": "Loss on disposal",
    "assets.journal.repair_account": "Repairs",
    "assets.journal.insurance_receivable_account": "Insurance receivable",
    "losses.journal.loss_account": "Theft losses",
    "losses.journal.recovery_account": "Insurance recoveries",
    "inventory.journal.inventory_account": "Inventory",
    "inventory.journal.shrinkage_account": "Shrinkage",
    "inventory.journal.waste_account": "Spoilage",
    "inventory.journal.evaporation_account": "Evaporation",
}


class Books:
    """A box with dan's chart of accounts and the account settings."""

    def __init__(self, box, owner="dan"):
        self.box = box
        self.owner = owner
        self.acct = {}
        for name, kind, code in ACCOUNTS:
            self.acct[name] = self.create("fin_accounts", {"name": name, "account_type": kind, "code": code})
        for key, name in SETTINGS.items():
            status, body = box.call("admin", "POST", "/collections/app_settings/records",
                                    {"key": key, "value": self.acct[name]})
            assert status == 201, body

    def call(self, method, path, body=None, who=None):
        return self.box.call(who or self.owner, method, path, body)

    def create(self, collection, record, who=None, expect=201):
        who = who or self.owner
        status, body = self.box.call(who, "POST", f"/collections/{collection}/records",
                                     {"owner_id": who, **record})
        assert status == expect, (collection, status, body)
        return body["record"]["id"] if status == 201 else body

    def put(self, collection, record_id, changes, who=None):
        return self.box.call(who or self.owner, "PUT", f"/collections/{collection}/records/{record_id}", changes)

    def get(self, collection, record_id, who=None):
        status, body = self.box.call(who or self.owner, "GET", f"/collections/{collection}/records/{record_id}")
        assert status == 200, body
        return body["record"]

    def run(self, as_of, who=None, **target):
        status, body = self.box.call(who or self.owner, "POST", "/objects/action_asset_books",
                                     {"as_of": as_of, **target})
        assert status == 200, body
        return body

    def asset(self, name, cost, in_service, life, salvage=0, **extra):
        return self.create("fixed_assets", {
            "name": name, "cost_cents": cost, "placed_in_service_on": in_service,
            "status": "in_service", "book_life_months": life, "book_salvage_cents": salvage, **extra})

    def journals(self):
        return [j for j in object_records.read_collection_records("fin_journals", base_dir=self.box.data_dir)
                if j.get("owner_id") == self.owner]

    def journal(self, marker):
        found = [j for j in self.journals() if j.get("generated_from") == marker]
        assert len(found) == 1, (marker, found)
        return found[0]

    def lines(self, journal_id):
        return {(self.name_of(l["account_id"]), int(l["debit_cents"] or 0), int(l["credit_cents"] or 0))
                for l in object_records.read_collection_records("fin_journal_lines", base_dir=self.box.data_dir)
                if l["journal_id"] == journal_id}

    def name_of(self, account_id):
        return next(name for name, acct in self.acct.items() if acct == account_id)

    def balances(self):
        """{account name: debit minus credit} over posted journals."""
        rows = object_finance.trial_balance(base_dir=self.box.data_dir, owner=self.owner)
        return {self.name_of(r["account_id"]): r["debit_total_cents"] - r["credit_total_cents"] for r in rows}

    def hand_journal(self, date, description, debit, credit, amount, reference):
        jid = self.create("fin_journals", {"date": date, "description": description, "reference": reference})
        self.create("fin_journal_lines", {"journal_id": jid, "account_id": self.acct[debit], "debit_cents": amount,
                                          "credit_cents": 0})
        self.create("fin_journal_lines", {"journal_id": jid, "account_id": self.acct[credit], "debit_cents": 0,
                                          "credit_cents": amount})
        status, body = self.put("fin_journals", jid, {"status": "posted"})
        assert status == 200, body
        return jid


@pytest.fixture
def books():
    with Sandbox(["app-assets"]) as box:
        box.add_user("dan", roles=["owner"])     # the owner keeps the books (decision 5)
        box.add_user("mgr", roles=["manager"])
        box.add_user("eve")
        yield Books(box)


def react(box, handler_id, payload):
    """Run a HANDLES handler exactly as object_change_dispatch does: method
    EVENT, the change's payload, the installed objects."""
    runtime = python_object_runtime.PythonObjectRuntime(base_dir=box.data_dir)
    result = object_execution.execute_object(
        runtime, object_execution.ObjectExecutionRequest(handler_id, method="EVENT", payload=payload),
        roots=[box.objects_dir])
    assert result.ok, result.error
    return result.result


def depreciation_markers(books, asset_id):
    prefix = f"fixed_assets/{asset_id}/depreciation/"
    return sorted(j["generated_from"][len(prefix):] for j in books.journals()
                  if str(j.get("generated_from") or "").startswith(prefix))


# --- the package is wired --------------------------------------------------

def test_the_schemas_name_the_hooks_and_checks_the_manifest_ships():
    """A hook or check is wired by the schema and found by object id; a name
    that matches nothing installs cleanly and refuses every write (503)."""
    manifest = json.loads((PACKAGE / "dbbasic-package.json").read_text())
    objects = {o["id"] for o in manifest["objects"]}
    for path in (PACKAGE / "schemas").glob("*.json"):
        schema = json.loads(path.read_text())
        for check in schema.get("locked_checks", []):
            assert check["object"] in objects, (path.name, check)
        hook = schema.get("hooks", {}).get("before_write")
        if hook:
            assert hook in objects
    loss = json.loads((PACKAGE / "schemas" / "loss_events.json").read_text())
    assert loss["hooks"] == {"before_write": "hook_loss_events"}
    assert {s["object_id"] for s in manifest["schedules"]} == {"system_asset_books"}
    source = (PACKAGE / "objects" / "system" / "asset_books.py").read_text()
    assert "POST = EVENT" in source, "the scheduler calls POST, the dispatcher EVENT"


# --- the arithmetic, by hand ------------------------------------------------

def test_straight_line_puts_the_odd_cents_where_the_running_total_crosses_them():
    # 1000 over 3 months: floor(1000*1/3)=333, floor(1000*2/3)=666, 1000.
    assert object_assets.component_amounts(1000, 0, 3, "straight_line") == [333, 333, 334]
    # 30000.00 cost, 6000.00 salvage, 60 months: 2,400,000 / 60 = 40,000 a month.
    amounts = object_assets.component_amounts(3_000_000, 600_000, 60, "straight_line")
    assert set(amounts) == {40_000} and sum(amounts) == 2_400_000


def test_declining_balance_switches_to_straight_line_and_stops_at_salvage():
    # cost 10000, salvage 1000, 4 months, double declining (2/4 = 50% a month):
    # m1 10000*.5=5000 (SL 9000/4=2250); m2 5000*.5=2500 (SL 4000/3=1333);
    # m3 2500*.5=1250 (SL 1500/2=750); m4 the rest above salvage: 1250-1000=250.
    assert object_assets.component_amounts(10_000, 1_000, 4, "declining", 20_000) == [5000, 2500, 1250, 250]
    # 150% over 10 months on 100000, salvage 10000: never below salvage, exactly to it.
    amounts = object_assets.component_amounts(100_000, 10_000, 10, "declining", 15_000)
    assert sum(amounts) == 90_000 and all(a >= 0 for a in amounts)
    assert object_assets.component_amounts(5000, 0, 12, "none") == []


def test_disposal_gain_and_loss_by_hand():
    # cost 12,000.00, 18 months of 250.00 = 4,500.00 accumulated, NBV 7,500.00.
    sold_low = object_assets.disposal_result(1_200_000, 450_000, 700_000, 0)
    assert sold_low["net_book_value_cents"] == 750_000
    assert sold_low["gain_loss_cents"] == -50_000          # 7,000 - 7,500
    sold_high = object_assets.disposal_result(1_200_000, 450_000, 800_000, 0)
    assert sold_high["gain_loss_cents"] == 50_000          # 8,000 - 7,500
    accounts = {k: k for k in ("cost", "accumulated", "proceeds", "insurance", "gain", "loss")}
    lines = object_assets.disposal_lines(sold_low, accounts)
    assert sum(l["debit_cents"] for l in lines) == sum(l["credit_cents"] for l in lines) == 1_200_000


# --- depreciation through HTTP ----------------------------------------------

def test_monthly_depreciation_posts_once_per_asset_month_and_replays_post_nothing(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60, salvage=600_000)
    first = books.run("2025-06-30", asset_id=van)
    assert first["ok"] and first["posted"] == 7          # capitalization + Jan..Jun
    assert depreciation_markers(books, van) == [f"2025-0{m}" for m in range(1, 7)]
    june = books.journal(f"fixed_assets/{van}/depreciation/2025-06")
    assert june["date"] == "2025-06-30" and june["status"] == "posted"
    assert books.lines(june["id"]) == {("Depreciation expense", 40_000, 0),
                                       ("Accumulated depreciation", 0, 40_000)}
    count = len(books.journals())
    # The same run again, the whole-register run, and the scheduled pass's
    # reaction for this asset: nothing new.
    assert books.run("2025-06-30", asset_id=van)["posted"] == 0
    assert books.run("2025-06-30")["posted"] == 0
    status, body = books.box.call("admin", "POST", "/objects/system_asset_books",
                                  {"collection": "fixed_assets", "record_id": van})
    assert status == 200 and body["ok"]
    # (the reaction runs as of today, so it books the months since June --
    # still once each, and never June again)
    markers = depreciation_markers(books, van)
    assert len(markers) == len(set(markers))
    assert books.run("2025-06-30", asset_id=van)["posted"] == 0
    assert len(books.journals()) == count + len(markers) - 6
    balances = books.balances()
    assert sum(balances.values()) == 0


def test_a_month_is_booked_after_it_ends_and_never_ahead_of_time(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60, salvage=600_000)
    books.run("2025-04-29", asset_id=van)
    assert depreciation_markers(books, van) == ["2025-01", "2025-02", "2025-03"]
    status, body = books.call("POST", "/objects/action_asset_books", {"as_of": "2999-01-31", "asset_id": van})
    assert status == 400 and "ahead of time" in body["error"]


def test_depreciation_stops_at_end_of_life_on_salvage(books):
    # 1,000.00 over 3 months, salvage 100.00: 300, 300, 300; nothing after.
    tool = books.asset("Drill", 100_000, "2025-01-20", 3, salvage=10_000)
    books.run("2025-12-31", asset_id=tool)
    assert depreciation_markers(books, tool) == ["2025-01", "2025-02", "2025-03"]
    balances = books.balances()
    assert balances["Accumulated depreciation"] == -90_000      # NBV 100.00 = salvage


def test_a_closed_period_books_on_the_first_open_day_flagged_for_review(books):
    books.create("fin_closed_periods", {"start_date": "2025-01-01", "end_date": "2025-03-31",
                                        "reason": "Q1 filed"})
    van = books.asset("Van", 3_000_000, "2025-01-10", 60, salvage=600_000)
    books.run("2025-04-30", asset_id=van)
    for month in ("2025-01", "2025-02", "2025-03"):
        journal = books.journal(f"fixed_assets/{van}/depreciation/{month}")
        assert journal["date"] == "2025-04-01"
        assert journal["occurred_on"] == object_assets.month_end(month)
        assert journal["period_review"] == "pending" and journal["status"] == "posted"
    capital = books.journal(f"fixed_assets/{van}/capitalization")
    assert capital["date"] == "2025-04-01" and capital["occurred_on"] == "2025-01-10"
    april = books.journal(f"fixed_assets/{van}/depreciation/2025-04")
    assert april["date"] == "2025-04-30" and not april.get("period_review")
    # Nothing landed inside the closed quarter.
    assert not [j for j in books.journals() if "2025-01-01" <= j["date"] <= "2025-03-31"]
    assert books.run("2025-04-30", asset_id=van)["posted"] == 0


def test_an_unconfigured_account_waits_and_books_nothing(books):
    status, rows = books.box.call("admin", "GET", "/collections/app_settings/records?key=assets.journal.funding_account")
    setting = rows["records"][0]["id"]
    assert books.box.call("admin", "DELETE", f"/collections/app_settings/records/{setting}")[0] in (200, 204)
    van = books.asset("Van", 3_000_000, "2025-01-10", 60)
    report = books.run("2025-06-30", asset_id=van)
    waiting = report["assets"][0]["waiting"]
    assert waiting[0]["step"] == "capitalization" and "funding" in waiting[0]["needs"][0]
    assert report["posted"] == 0 and not books.journals()
    # Booked elsewhere: depreciation goes ahead without a capitalization.
    other = books.asset("Oven", 1_200_000, "2025-01-10", 48, capitalization="booked_elsewhere")
    assert books.run("2025-02-28", asset_id=other)["posted"] == 2


def test_an_in_service_asset_is_frozen_and_only_a_posted_disposal_disposes_it(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60)
    status, body = books.put("fixed_assets", van, {"cost_cents": 1})
    assert status == 409 and body["code"] == "record_locked"
    assert books.put("fixed_assets", van, {"location": "Depot 2", "custodian": "Sam"})[0] == 200
    status, body = books.put("fixed_assets", van, {"status": "disposed"})
    assert status == 409 and body["code"] == "check_refused"
    assert books.box.call("dan", "DELETE", f"/collections/fixed_assets/records/{van}")[0] == 409
    refused = books.create("fixed_assets", {"name": "x", "cost_cents": 5, "status": "disposed",
                                            "placed_in_service_on": "2025-01-01", "book_life_months": 12},
                           expect=400)
    # A create off the default is judged as the move draft -> disposed, and the
    # map says no (as an update orders it: the map, then the checks), so the
    # answer is the map's 400, not the check's 409. Still a refusal.
    assert "cannot move from 'draft' to 'disposed'" in refused["error"]


# --- disposals --------------------------------------------------------------

def test_a_sale_below_book_value_books_the_loss_worked_by_hand(books):
    # Cost 12,000.00 in service Jan 2024, 48 months, no salvage: 250.00 a
    # month. Sold 2025-07-15: Jan 2024..Jun 2025 is 18 months = 4,500.00
    # accumulated (July, the month of sale, is not depreciated). NBV
    # 7,500.00; sold for 7,000.00: a loss of 500.00.
    press = books.asset("Press", 1_200_000, "2024-01-05", 48)
    books.run("2025-05-31", asset_id=press)
    sale = books.create("asset_disposals", {"asset_id": press, "disposed_on": "2025-07-15", "kind": "sale",
                                            "proceeds_cents": 700_000, "counterparty": "A. Buyer",
                                            "evidence_refs": "bill of sale BS-77"})
    books.run("2025-12-31", asset_id=press)
    stamped = books.get("asset_disposals", sale)
    assert stamped["status"] == "posted"
    assert (stamped["cost_basis_cents"], stamped["accumulated_depreciation_cents"],
            stamped["net_book_value_cents"], stamped["gain_loss_cents"]) == ("1200000", "450000", "750000", "-50000")
    journal = books.journal(f"asset_disposals/{sale}")
    assert journal["date"] == "2025-07-15" and stamped["journal_id"] == journal["id"]
    assert books.lines(journal["id"]) == {("Accumulated depreciation", 450_000, 0), ("Cash", 700_000, 0),
                                          ("Loss on disposal", 50_000, 0), ("Equipment", 0, 1_200_000)}
    assert depreciation_markers(books, press)[-1] == "2025-06"     # nothing after disposal
    assert books.get("fixed_assets", press)["status"] == "disposed"
    assert books.put("fixed_assets", press, {"location": "gone"})[0] == 409
    assert books.put("asset_disposals", sale, {"proceeds_cents": 1})[0] == 409
    balances = books.balances()
    assert balances.get("Equipment", 0) == 0 and balances.get("Accumulated depreciation", 0) == 0
    assert balances["Loss on disposal"] == 50_000 and sum(balances.values()) == 0
    assert books.run("2025-12-31", asset_id=press)["posted"] == 0


def test_a_sale_above_book_value_books_the_gain(books):
    press = books.asset("Press", 1_200_000, "2024-01-05", 48)
    sale = books.create("asset_disposals", {"asset_id": press, "disposed_on": "2025-07-15", "kind": "sale",
                                            "proceeds_cents": 800_000, "evidence_refs": "BS-78"})
    books.run("2025-12-31", asset_id=press)
    journal = books.journal(f"asset_disposals/{sale}")
    assert books.lines(journal["id"]) == {("Accumulated depreciation", 450_000, 0), ("Cash", 800_000, 0),
                                          ("Equipment", 0, 1_200_000), ("Gain on disposal", 0, 50_000)}


def test_a_theft_is_booked_only_once_somebody_else_approves_its_loss_event(books):
    # Laptop 2,400.00, 24 months, in service Feb 2025: 100.00 a month.
    # Stolen 2025-09-14: Feb..Aug = 7 months, 700.00. NBV 1,700.00, loss 1,700.00.
    laptop = books.asset("Laptop", 240_000, "2025-02-03", 24)
    event = books.create("loss_events", {"occurred_on": "2025-09-14", "discovered_on": "2025-09-15",
                                         "kind": "theft", "subject": "equipment", "asset_id": laptop,
                                         "what": "Laptop taken from the van",
                                         "how_discovered": "Van found unlocked on Monday morning",
                                         "estimated_amount_cents": 170_000})
    disposal = books.create("asset_disposals", {"asset_id": laptop, "disposed_on": "2025-09-14", "kind": "theft",
                                                "evidence_refs": "police report 25-11873",
                                                "loss_event_id": event})
    report = books.run("2025-12-31", asset_id=laptop)
    assert "approved" in report["assets"][0]["waiting"][0]["reason"]
    assert books.get("asset_disposals", disposal).get("status", "") == ""
    # The reporter cannot approve it; approving needs evidence and a final amount.
    status, body = books.put("loss_events", event, {"status": "approved"}, who="mgr")
    assert status == 400 and "required" in body["error"]
    status, body = books.put("loss_events", event, {"status": "approved", "final_amount_cents": 170_000,
                                                    "evidence_refs": "police report 25-11873"})
    assert status == 403 and "somebody other" in body["error"]
    status, body = books.put("loss_events", event, {"status": "approved", "final_amount_cents": 170_000,
                                                    "evidence_refs": "police report 25-11873"}, who="mgr")
    assert status == 200, body
    approved = books.get("loss_events", event)
    assert approved["reported_by"] == "dan" and approved["approved_by"] == "mgr" and approved["approved_at"]
    books.run("2025-12-31", asset_id=laptop)
    journal = books.journal(f"asset_disposals/{disposal}")
    assert books.lines(journal["id"]) == {("Accumulated depreciation", 70_000, 0),
                                          ("Loss on disposal", 170_000, 0), ("Equipment", 0, 240_000)}


def test_a_casualty_with_insurance_books_the_recovery_once(books):
    # Freezer 4,800.00 / 48 months from Mar 2025: 100.00 a month. Burst pipe
    # 2025-11-03: Mar..Oct = 800.00. NBV 4,000.00; insurer pays 3,500.00:
    # a loss of 500.00, and the recovery is on the disposal, not twice.
    freezer = books.asset("Freezer", 480_000, "2025-03-01", 48)
    event = books.create("loss_events", {"occurred_on": "2025-11-03", "kind": "casualty", "subject": "equipment",
                                         "asset_id": freezer, "what": "Freezer destroyed by a burst pipe",
                                         "how_discovered": "Water on the floor at opening",
                                         "evidence_refs": "photos IMG_4410-4418; plumber invoice 993",
                                         "estimated_amount_cents": 400_000, "insurance_status": "claimed",
                                         "insurance_claim_ref": "CLM-5521"})
    assert books.put("loss_events", event, {"status": "approved", "final_amount_cents": 400_000},
                     who="mgr")[0] == 200
    assert books.put("loss_events", event, {"insurance_status": "paid", "insurance_recovery_cents": 350_000,
                                            "recovered_on": "2025-11-28"})[0] == 200
    disposal = books.create("asset_disposals", {"asset_id": freezer, "disposed_on": "2025-11-03",
                                                "kind": "casualty", "insurance_recovery_cents": 350_000,
                                                "evidence_refs": "adjuster report CLM-5521",
                                                "loss_event_id": event})
    books.run("2025-12-31")
    journal = books.journal(f"asset_disposals/{disposal}")
    assert books.lines(journal["id"]) == {("Accumulated depreciation", 80_000, 0),
                                          ("Insurance receivable", 350_000, 0),
                                          ("Loss on disposal", 50_000, 0), ("Equipment", 0, 480_000)}
    assert not [j for j in books.journals() if j.get("generated_from") == f"loss_events/{event}/recovery"]
    # paid is final: the recovery cannot be restated.
    assert books.put("loss_events", event, {"insurance_recovery_cents": 1})[0] == 409


def test_a_disposal_cannot_be_dated_before_service_or_in_the_future(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60)
    books.create("asset_disposals", {"asset_id": van, "disposed_on": "2024-12-01", "kind": "scrap"}, expect=409)
    books.create("asset_disposals", {"asset_id": van, "disposed_on": "2999-01-01", "kind": "scrap"}, expect=409)
    books.create("asset_disposals", {"asset_id": van, "disposed_on": "2025-05-01", "kind": "theft"}, expect=400)
    draft = books.create("fixed_assets", {"name": "Spare", "cost_cents": 100, "book_life_months": 12})
    books.create("asset_disposals", {"asset_id": draft, "disposed_on": "2025-05-01", "kind": "scrap"}, expect=409)


# --- improvements and repairs -----------------------------------------------

def test_a_repair_is_expensed_and_an_improvement_is_capitalized_and_depreciated(books):
    # Van 36,000.00, salvage 6,000.00, 60 months: 500.00 a month from Jan.
    # Paint job (repair) 1,800.00 in April: an expense, schedule unchanged.
    # Engine rebuild (improvement) 7,200.00 in August over 36 months: +200.00
    # a month from August.
    van = books.asset("Van", 3_600_000, "2025-01-10", 60, salvage=600_000)
    paint = books.create("asset_work", {"asset_id": van, "performed_on": "2025-04-12", "amount_cents": 180_000,
                                        "description": "Repaint scratched panels", "treatment": "repair",
                                        "basis": "routine_maintenance",
                                        "reason": "Restores its ordinary condition; adds no life or value",
                                        "evidence_refs": "invoice PB-118"})
    engine = books.create("asset_work", {"asset_id": van, "performed_on": "2025-08-20", "amount_cents": 720_000,
                                         "description": "Engine rebuild", "treatment": "improvement",
                                         "basis": "restoration", "life_months": 36,
                                         "reason": "Rebuilt engine extends the van's life by three years",
                                         "evidence_refs": "invoice GA-2291"})
    books.run("2025-12-31", asset_id=van)
    assert books.lines(books.journal(f"asset_work/{paint}")["id"]) == {("Repairs", 180_000, 0), ("Cash", 0, 180_000)}
    assert books.lines(books.journal(f"asset_work/{engine}")["id"]) == {("Equipment", 720_000, 0),
                                                                        ("Cash", 0, 720_000)}
    july = books.journal(f"fixed_assets/{van}/depreciation/2025-07")
    august = books.journal(f"fixed_assets/{van}/depreciation/2025-08")
    assert ("Depreciation expense", 50_000, 0) in books.lines(july["id"])
    assert ("Depreciation expense", 70_000, 0) in books.lines(august["id"])
    balances = books.balances()
    assert balances["Accumulated depreciation"] == -(12 * 50_000 + 5 * 20_000)
    assert balances["Repairs"] == 180_000 and balances["Equipment"] == 4_320_000
    assert books.get("asset_work", engine)["status"] == "posted"
    assert books.put("asset_work", engine, {"amount_cents": 1})[0] == 409
    assert books.put("asset_work", engine, {"notes": "warranty 24 months"})[0] == 200


def test_a_late_improvement_is_caught_up_in_the_next_unbooked_month(books):
    # 1,200.00 over 12 months from Jan = 100.00 a month; booked Jan..Jun.
    # An improvement of 600.00 dated March, 6 months life, recorded in July:
    # March..June already booked without it (4 x 100.00 missing), so July
    # books 100.00 + 4 x 100.00 + 100.00 = 600.00, and the totals agree.
    tool = books.asset("Lathe", 120_000, "2025-01-02", 12)
    books.run("2025-06-30", asset_id=tool)
    books.create("asset_work", {"asset_id": tool, "performed_on": "2025-03-05", "amount_cents": 60_000,
                                "description": "Digital readout", "treatment": "improvement",
                                "basis": "betterment", "life_months": 6,
                                "reason": "Adds a capability it did not have"})
    books.run("2025-07-31", asset_id=tool)
    july = books.journal(f"fixed_assets/{tool}/depreciation/2025-07")
    assert ("Depreciation expense", 60_000, 0) in books.lines(july["id"])
    status, body = books.call("GET", f"/objects/action_asset_books?asset_id={tool}")
    assert status == 200
    july_row = next(r for r in body["book"]["rows"] if r["month"] == "2025-07")
    assert july_row["accumulated_cents"] == body["booked_total_cents"] == 7 * 10_000 + 5 * 10_000


def test_work_must_fit_the_asset_and_its_rule_of_thumb(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60)
    base = {"asset_id": van, "performed_on": "2025-05-01", "amount_cents": 100, "description": "x", "reason": "why not"}
    books.create("asset_work", {**base, "treatment": "improvement", "basis": "routine_maintenance"}, expect=409)
    books.create("asset_work", {**base, "treatment": "repair", "basis": "betterment"}, expect=409)
    books.create("asset_work", {**base, "performed_on": "2024-12-31", "treatment": "repair",
                                "basis": "routine_maintenance"}, expect=409)
    books.create("asset_work", {**base, "performed_on": "2999-01-01", "treatment": "repair",
                                "basis": "routine_maintenance"}, expect=409)
    books.create("asset_work", {**base, "treatment": "repair", "basis": "de_minimis"})


# --- loss events --------------------------------------------------------------

def test_an_unapproved_loss_is_counted_until_somebody_else_decides_it(books):
    status, body = books.box.call("dan", "GET", "/objects/action_nav_entries")
    assert "losses_to_approve" not in {row["id"] for row in body["attention"]}
    event = books.create("loss_events", {"occurred_on": "2025-05-02", "kind": "shrinkage", "subject": "inventory",
                                         "what": "Two cases of tonic", "how_discovered": "Shelf count",
                                         "estimated_amount_cents": 4_800})
    for who in ("dan", "mgr"):
        status, body = books.box.call(who, "GET", "/objects/action_nav_entries")
        rows = {row["id"]: row for row in body["attention"]}
        assert rows["losses_to_approve"]["count"] == 1, who
    status, body = books.box.call("eve", "GET", "/objects/action_nav_entries")
    assert "losses_to_approve" not in {row["id"] for row in body["attention"]}
    assert books.put("loss_events", event, {"status": "rejected"}, who="mgr")[0] == 200
    status, body = books.box.call("dan", "GET", "/objects/action_nav_entries")
    assert "losses_to_approve" not in {row["id"] for row in body["attention"]}


def test_the_stamps_are_never_typed_and_an_approved_loss_is_frozen(books):
    status, body = books.call("POST", "/collections/loss_events/records", {
        "owner_id": "dan", "occurred_on": "2025-05-02", "kind": "other", "subject": "other", "what": "Float",
        "how_discovered": "Till short", "reported_by": "mgr", "approved_by": "mgr"})
    assert status == 201
    event = body["record"]["id"]
    assert body["record"]["reported_by"] == "dan" and not body["record"].get("approved_by")
    assert books.put("loss_events", event, {"reported_by": "eve"})[0] == 400
    assert books.create("loss_events", {"occurred_on": "2025-05-02", "kind": "other", "subject": "other",
                                        "what": "x", "how_discovered": "y", "status": "approved"}, expect=400)
    assert books.put("loss_events", event, {"status": "approved", "final_amount_cents": 2_000,
                                            "evidence_refs": "till roll 0502"}, who="mgr")[0] == 200
    assert books.put("loss_events", event, {"what": "Something else"}, who="mgr")[0] == 409
    assert books.box.call("dan", "DELETE", f"/collections/loss_events/records/{event}")[0] in (403, 409)
    # Other people's losses are not theirs to see.
    assert books.box.call("eve", "GET", f"/collections/loss_events/records/{event}")[0] in (403, 404)


def test_the_locked_check_refuses_a_self_approval_from_any_writer(books):
    with pytest.raises(object_records.CheckRefusedError):
        object_records.create_collection_record("loss_events", {
            "id": "le-1", "occurred_on": "2025-01-01", "kind": "other", "subject": "other", "what": "x",
            "how_discovered": "y", "status": "approved", "reported_by": "dan", "approved_by": "dan",
            "final_amount_cents": "1", "evidence_refs": "z", "owner_id": "dan"}, base_dir=books.box.data_dir)


def test_a_loss_nothing_else_books_is_written_off_on_approval_and_recovered_once(books):
    # A stolen cash float of 200.00, insured; the insurer pays 150.00.
    event = books.create("loss_events", {"occurred_on": "2025-05-02", "kind": "theft", "subject": "other",
                                         "what": "Cash float taken from the till", "how_discovered": "Till short at close",
                                         "write_off_account_id": books.acct["Cash"],
                                         "evidence_refs": "police report 25-7781; till roll 0502",
                                         "insurance_status": "claimed", "insurance_claim_ref": "CLM-90"})
    books.run("2025-12-31", loss_event_id=event)
    assert not [j for j in books.journals() if str(j.get("generated_from")).startswith("loss_events/")]
    books.put("loss_events", event, {"status": "approved", "final_amount_cents": 20_000}, who="mgr")
    books.run("2025-12-31", loss_event_id=event)
    writeoff = books.journal(f"loss_events/{event}")
    assert books.lines(writeoff["id"]) == {("Theft losses", 20_000, 0), ("Cash", 0, 20_000)}
    books.put("loss_events", event, {"insurance_status": "paid", "insurance_recovery_cents": 15_000,
                                     "recovered_on": "2025-06-30"})
    books.run("2025-12-31", loss_event_id=event)
    books.run("2025-12-31")
    recovery = books.journal(f"loss_events/{event}/recovery")
    assert recovery["date"] == "2025-06-30"
    assert books.lines(recovery["id"]) == {("Insurance receivable", 15_000, 0), ("Insurance recoveries", 0, 15_000)}
    stamped = books.get("loss_events", event)
    assert stamped["writeoff_journal_id"] == writeoff["id"] and stamped["recovery_journal_id"] == recovery["id"]


# --- permissions ------------------------------------------------------------------

def test_somebody_elses_assets_are_not_found(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60)
    assert books.box.call("eve", "GET", f"/collections/fixed_assets/records/{van}")[0] in (403, 404)
    status, body = books.box.call("eve", "POST", "/objects/action_asset_books", {"asset_id": van})
    assert status == 404
    assert books.box.call("eve", "GET", f"/objects/action_asset_books?asset_id={van}")[0] == 404
    assert books.box.call("eve", "GET", f"/objects/site_asset_schedule?asset_id={van}")[0] == 404
    status, body = books.box.call("eve", "POST", "/collections/asset_work/records", {
        "owner_id": "eve", "asset_id": van, "performed_on": "2025-05-01", "amount_cents": 1, "description": "x",
        "treatment": "repair", "basis": "routine_maintenance", "reason": "mine now"})
    assert status == 400 and "missing record" in body["error"]
    # eve's whole-register run touches nothing of dan's.
    status, body = books.box.call("eve", "POST", "/objects/action_asset_books", {"as_of": "2025-06-30"})
    assert status == 200 and body["assets"] == [] and not books.journals()
    status, page = books.call("GET", f"/objects/site_asset_schedule?asset_id={van}")
    assert status == 200 and "Book depreciation" in page and "ask your accountant" in page


def test_tax_columns_are_shown_and_never_booked(books):
    van = books.asset("Van", 3_000_000, "2025-01-10", 60, tax_method="operator_entered")
    books.create("asset_tax_entries", {"asset_id": van, "tax_year": 2025, "amount_cents": 600_000,
                                       "basis_note": "MACRS 5-year half-year, per accountant letter 2026-02-10"})
    books.run("2025-12-31", asset_id=van)
    status, body = books.call("GET", f"/objects/action_asset_books?asset_id={van}")
    assert body["tax"]["rows"] == [{"year": 2025, "amount_cents": 600_000,
                                    "basis_note": "MACRS 5-year half-year, per accountant letter 2026-02-10"}]
    assert "ask your accountant" in body["tax"]["note"]
    assert books.balances()["Depreciation expense"] == 12 * 50_000   # book, not tax
    simple = books.asset("Oven", 1_200_000, "2025-07-01", 120, tax_method="straight_line", tax_life_months=60)
    status, body = books.call("GET", f"/objects/action_asset_books?asset_id={simple}")
    assert body["tax"]["rows"] == [{"year": 2025, "amount_cents": 6 * 20_000, "basis_note": "simple method"},
                                   {"year": 2026, "amount_cents": 12 * 20_000, "basis_note": "simple method"},
                                   {"year": 2027, "amount_cents": 12 * 20_000, "basis_note": "simple method"},
                                   {"year": 2028, "amount_cents": 12 * 20_000, "basis_note": "simple method"},
                                   {"year": 2029, "amount_cents": 12 * 20_000, "basis_note": "simple method"},
                                   {"year": 2030, "amount_cents": 6 * 20_000, "basis_note": "simple method"}]


# --- stock: a count above normal opens a loss event ------------------------------
# (decimal quantities and the new loss reasons on their own, without app-assets:
# tests/test_stock_losses_and_decimals.py)

def _whisky(books, expected_bps="250"):
    product = books.create("products", {"name": "Whisky (cask)", "unit": "L", "cost_cents": 1_100,
                                        "expected_loss_bps": expected_bps})
    shelf = books.create("locations", {"name": "Bonded store", "location_type": "warehouse"})
    return product, shelf


def test_a_count_shortage_above_normal_opens_a_loss_event_for_somebody_else(books):
    product, shelf = _whisky(books, expected_bps="200")
    books.create("stock_moves", {"product_id": product, "to_location_id": shelf, "quantity": "200.5",
                                 "unit_cost_cents": 1_100, "reason": "purchase", "occurred_at": "2025-01-05"})
    # 194.2 of 200.5: 6.3 short = 314.2 bps > 200
    status, body = books.call("POST", "/objects/action_apply_count", {
        "product_id": product, "location_id": shelf, "counted_qty": "194.2", "counted_on": "2025-12-15",
        "reason": "evaporation"})
    assert status == 200 and body["expected_loss"]["above_expected"] is True
    assert body["expected_loss"]["actual_bps"] == 314
    event = books.get("loss_events", body["expected_loss"]["loss_event"]["id"])
    assert (event["status"], event["kind"], event["subject"], event["reported_by"],
            event["stock_move_id"], event["estimated_amount_cents"]) == (
        "reported", "evaporation", "inventory", "dan", body["move_id"], "6930")   # 6.3 x 1100
    assert books.put("loss_events", event["id"], {"status": "approved", "final_amount_cents": 6_930,
                                                   "evidence_refs": "count sheet CS-12"})[0] == 403
    assert books.put("loss_events", event["id"], {"status": "approved", "final_amount_cents": 6_930,
                                                   "evidence_refs": "count sheet CS-12"}, who="mgr")[0] == 200
    # The loss is booked by the count's move, so approval books nothing more.
    report = books.run("2025-12-31", loss_event_id=event["id"])
    assert report["posted"] == 0
    # An overage cannot be evaporation.
    status, body = books.call("POST", "/objects/action_apply_count", {
        "product_id": product, "location_id": shelf, "counted_qty": "500", "reason": "evaporation"})
    assert status == 400


# --- a year of books ------------------------------------------------------------------

def book_a_year(books):
    """2025 for a small food business, the way it would be entered. Returns
    the ids the checks need. Worked by hand in test_a_year_balances_and_
    every_number_traces_to_evidence_and_approval."""
    ids = {}
    b = books
    b.hand_journal("2025-01-01", "Owner's capital", "Cash", "Owner equity", 10_000_000, "bank statement Jan 2025")
    # The van, its paint job (repair) and engine rebuild (improvement).
    ids["van"] = b.asset("Delivery van", 3_600_000, "2025-01-10", 60, salvage=600_000,
                         asset_tag="VIN 1FTBW3XG", custodian="Sam", location="Depot",
                         tax_method="operator_entered", acquired_on="2025-01-08")
    ids["paint"] = b.create("asset_work", {"asset_id": ids["van"], "performed_on": "2025-04-12", "amount_cents": 180_000,
                                           "description": "Paint job", "treatment": "repair",
                                           "basis": "routine_maintenance",
                                           "reason": "Repaints worn panels: keeps it in ordinary condition",
                                           "evidence_refs": "invoice PB-118"})
    ids["engine"] = b.create("asset_work", {"asset_id": ids["van"], "performed_on": "2025-08-20", "amount_cents": 720_000,
                                            "description": "Engine rebuild", "treatment": "improvement",
                                            "basis": "restoration", "life_months": 36,
                                            "reason": "Rebuilt engine extends the van's life by three years",
                                            "evidence_refs": "invoice GA-2291"})
    # A laptop, stolen in September.
    ids["laptop"] = b.asset("Laptop", 240_000, "2025-02-03", 24, asset_tag="SN C02X")
    ids["theft"] = b.create("loss_events", {"occurred_on": "2025-09-14", "discovered_on": "2025-09-15",
                                            "kind": "theft", "subject": "equipment", "asset_id": ids["laptop"],
                                            "what": "Laptop taken from the van",
                                            "how_discovered": "Van found unlocked on Monday morning",
                                            "evidence_refs": "police report 25-11873",
                                            "estimated_amount_cents": 170_000})
    ids["theft_disposal"] = b.create("asset_disposals", {"asset_id": ids["laptop"], "disposed_on": "2025-09-14",
                                                         "kind": "theft", "evidence_refs": "police report 25-11873",
                                                         "loss_event_id": ids["theft"]})
    # A freezer, lost to a burst pipe in November; the insurer pays 3,500.00.
    ids["freezer"] = b.asset("Chest freezer", 480_000, "2025-03-01", 48)
    ids["casualty"] = b.create("loss_events", {"occurred_on": "2025-11-03", "kind": "casualty",
                                               "subject": "equipment", "asset_id": ids["freezer"],
                                               "what": "Freezer destroyed by a burst pipe",
                                               "how_discovered": "Water on the floor at opening",
                                               "evidence_refs": "photos IMG_4410-4418; plumber invoice 993",
                                               "estimated_amount_cents": 400_000, "insurance_status": "claimed",
                                               "insurance_claim_ref": "CLM-5521"})
    ids["casualty_disposal"] = b.create("asset_disposals", {"asset_id": ids["freezer"], "disposed_on": "2025-11-03",
                                                            "kind": "casualty", "insurance_recovery_cents": 350_000,
                                                            "counterparty": "Mutual Insurance",
                                                            "evidence_refs": "adjuster report CLM-5521",
                                                            "loss_event_id": ids["casualty"]})
    # Stock: cheese (a spoiled batch) and a whisky cask (evaporation at count).
    store = b.create("locations", {"name": "Store room", "location_type": "warehouse"})
    ids["cheese"] = b.create("products", {"name": "Cheese wheel", "unit": "each", "cost_cents": 1_500})
    ids["whisky"] = b.create("products", {"name": "Whisky (cask)", "unit": "L", "cost_cents": 4_000,
                                          "expected_loss_bps": "200"})
    b.create("stock_moves", {"product_id": ids["cheese"], "to_location_id": store, "quantity": "200",
                             "unit_cost_cents": 1_500, "reason": "purchase", "occurred_at": "2025-05-02",
                             "reference": "supplier invoice CH-4"})
    b.hand_journal("2025-05-02", "Cheese purchase", "Inventory", "Cash", 300_000, "supplier invoice CH-4")
    b.create("stock_moves", {"product_id": ids["whisky"], "to_location_id": store, "quantity": "200.5",
                             "unit_cost_cents": 4_000, "reason": "purchase", "occurred_at": "2025-02-10",
                             "reference": "distillery invoice D-17"})
    b.hand_journal("2025-02-10", "Whisky cask purchase", "Inventory", "Cash", 802_000, "distillery invoice D-17")
    ids["spoiled"] = b.create("stock_moves", {"product_id": ids["cheese"], "from_location_id": store,
                                              "quantity": "12", "reason": "waste", "occurred_at": "2025-06-20",
                                              "reference": "fridge failure 06-20"})
    # system_stock_books is a reaction (off on this box): run it as the daemon would.
    body = react(b.box, "system_stock_books", {"action": "create", "collection": "stock_moves",
                                               "record_id": ids["spoiled"]})
    assert body.get("posted"), body
    ids["spoilage"] = b.create("loss_events", {"occurred_on": "2025-06-20", "kind": "spoilage", "subject": "inventory",
                                               "what": "12 cheese wheels spoiled", "product_id": ids["cheese"],
                                               "stock_move_id": ids["spoiled"],
                                               "how_discovered": "Walk-in fridge at 11C at opening",
                                               "evidence_refs": "temperature log 06-20; photo IMG_3301",
                                               "estimated_amount_cents": 18_000})
    status, body = b.call("POST", "/objects/action_apply_count", {
        "product_id": ids["whisky"], "location_id": store, "counted_qty": "194.2",
        "counted_on": "2025-12-15", "reason": "evaporation"})
    assert status == 200 and body["expected_loss"]["above_expected"], body
    ids["evaporated"] = body["move_id"]
    ids["evaporation"] = body["expected_loss"]["loss_event"]["id"]
    # Somebody else approves every loss, with the evidence.
    for event, amount, evidence in ((ids["theft"], 170_000, None), (ids["casualty"], 400_000, None),
                                    (ids["spoilage"], 18_000, None),
                                    (ids["evaporation"], 25_200, "count sheet CS-2025-12")):
        changes = {"status": "approved", "final_amount_cents": amount}
        if evidence:
            changes["evidence_refs"] = evidence
        status, body = b.put("loss_events", event, changes, who="mgr")
        assert status == 200, body
    assert b.put("loss_events", ids["casualty"], {"insurance_status": "paid", "insurance_recovery_cents": 350_000,
                                                  "recovered_on": "2025-11-28"})[0] == 200
    # Year end: book the register, then book it again (a replay posts nothing).
    first = b.run("2025-12-31")
    assert first["ok"], first
    assert b.run("2025-12-31")["posted"] == 0
    return ids


def test_a_year_balances_and_every_number_traces_to_evidence_and_approval(books):
    ids = book_a_year(books)
    balances = books.balances()
    # By hand:
    # Cash 10,000,000 - van 3,600,000 - paint 180,000 - engine 720,000
    #   - laptop 240,000 - freezer 480,000 - cheese 300,000 - whisky 802,000 = 3,678,000
    # Equipment 3,600,000 + 720,000 (engine) + 240,000 + 480,000 - 240,000 - 480,000 = 4,320,000
    # Depreciation: van 12 x 50,000 = 600,000; engine Aug-Dec 5 x 20,000 = 100,000;
    #   laptop Feb-Aug 7 x 10,000 = 70,000; freezer Mar-Oct 8 x 10,000 = 80,000 => 850,000
    # Accumulated at year end: 700,000 (laptop's and freezer's removed on disposal)
    # Loss on disposal: laptop NBV 170,000; freezer NBV 400,000 - 350,000 insurance = 50,000
    # Inventory 300,000 + 802,000 - 12 x 1,500 - 6.3 L x 4,000 (25,200) = 1,058,800
    assert balances == {
        "Cash": 3_678_000, "Equipment": 4_320_000, "Accumulated depreciation": -700_000,
        "Inventory": 1_058_800, "Insurance receivable": 350_000, "Owner equity": -10_000_000,
        "Depreciation expense": 850_000, "Repairs": 180_000, "Loss on disposal": 220_000,
        "Spoilage": 18_000, "Evaporation": 25_200,
    }
    assert sum(balances.values()) == 0                                        # the trial balance balances
    sheet = object_finance.balance_sheet(base_dir=books.box.data_dir, owner="dan", as_of="2025-12-31")
    assert sheet["balances"] and sheet["difference_cents"] == 0

    # Every journal traces to a record; every loss to an approved event with evidence.
    data = books.box.data_dir
    events = {e["id"]: e for e in object_records.read_collection_records("loss_events", base_dir=data)}
    disposals = {d["id"]: d for d in object_records.read_collection_records("asset_disposals", base_dir=data)}
    work = {w["id"]: w for w in object_records.read_collection_records("asset_work", base_dir=data)}
    moves = {m["id"]: m for m in object_records.read_collection_records("stock_moves", base_dir=data)}
    assets = {a["id"]: a for a in object_records.read_collection_records("fixed_assets", base_dir=data)}

    def approved_with_evidence(event):
        return (event["status"] == "approved" and event["evidence_refs"] and event["reported_by"]
                and event["approved_by"] and event["reported_by"] != event["approved_by"])

    for journal in books.journals():
        assert journal["status"] == "posted"
        marker = journal.get("generated_from") or ""
        kind, _, rest = marker.partition("/")
        if not marker:
            assert journal.get("reference"), journal                 # hand entry: its paper
        elif kind == "fixed_assets":
            assert rest.split("/")[0] in assets
        elif kind == "asset_work":
            row = work[rest]
            assert row["reason"] and row["basis"] and row["evidence_refs"] and row["journal_id"] == journal["id"]
        elif kind == "asset_disposals":
            disposal = disposals[rest]
            assert disposal["journal_id"] == journal["id"] and disposal["evidence_refs"]
            assert approved_with_evidence(events[disposal["loss_event_id"]])
        elif kind == "stock_moves":
            move = moves[rest]
            linked = [e for e in events.values() if e.get("stock_move_id") == move["id"]]
            assert linked and all(approved_with_evidence(e) for e in linked), move
        else:
            raise AssertionError(f"untraced journal {marker}")
    assert all(approved_with_evidence(e) for e in events.values())
    assert sorted(d["gain_loss_cents"] for d in disposals.values()) == ["-170000", "-50000"]
    assert books.get("fixed_assets", ids["laptop"])["status"] == "disposed"
